"""맥이 다 꺼졌을 때 폰 깨우기. GitHub Actions가 15분마다 부른다(.github/workflows/alert-wake.yml).
설계는 Tae Wireless 의 docs/알림 설계.md (약속 1·2·4, 움직임 5·6). 여기서는 알림 내용을 만들지도 보내지도 않는다.
폰에 내용 없는 푸시({i: "wake"}) 하나만 보내고, 페이지는 폰이 직접 읽는다.

하는 일:
  1. 보관함 pages/<보관함>/answers 에서 7분 안에 'jobs:' 소식을 남긴 맥이 있으면 끝. ('sleep:'·'bye'는 켜진 것이 아님)
  2. 일이 돌던 맥(jobs:n·sleep:n, n > 0)이 30분 넘게 24시간 안으로 조용하고, 그 '맥 소식 없음' 알림이 아직 없으면 깨운다.
  3. 요청·질문 페이지에서 이미 알린 표(answers/m_<페이지 표>)에 없는 새 글을 고른다.
  4. 새 요청은 바로 깨우고, 답은 마지막 답에서 5분이 지나야 깨운다. 덜 지난 답만 있으면 여기서 기다렸다가 1~3 을 한 번 더 본다.
저장소와 실행 기록이 공개라서 개수와 상태만 찍는다. 페이지 이름·제목·보관함·주제·번호·주소·응답 본문은 찍지 않는다.
필요한 값(환경 변수): QP_FEED 알림 목록 열쇠, TAE_BOX 보관함, TAE_TOPIC 숨은 주제, TAE_SENDER {"project","sender","pem"} JSON.
손으로 돌리기: python3 -I .github/alert_wake.py [보기|시험|깨우기]
  보기   보내지 않고 할 일만 찍음
  시험   번호 셈만 확인함
  깨우기 새 글이 없어도 깨우는 푸시를 한 번 보냄 (보내는 길 확인, Actions 의 Run workflow 칸에서도 고름). 새 글이 없으면 폰에는 아무것도 안 뜸
"""
import base64, hashlib, json, os, re, subprocess, sys, tempfile, time, urllib.error, urllib.parse, urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
# 아래 주소와 시간은 시험에서 바꿔 끼운다
DB = ""  # 비어 있으면 p/index.html 의 var DB
TOKEN_URL = "https://oauth2.googleapis.com/token"
FCM_URL = "https://fcm.googleapis.com"
ON = 7 * 60_000            # 이 안에 'jobs:' 소식이 있으면 켜진 맥
SILENT = 30 * 60_000       # 이만큼 조용하면 '소식 없음'
DAY = 86_400_000
QUIET = 5 * 60_000         # 답이 이만큼 더 안 오면 깨움
MAX_WAIT = 330             # 한 번 돌 때 기다리는 가장 긴 시간(초)
RETRY = 3                  # 보내기를 다시 하기 전에 쉬는 시간(초)
TOP = 600                  # 페이지마다 가장 새 글 600개만 (맥·폰과 같게)


# ---- 번호와 표 (약속 2) ----
def hexs(s, n): return hashlib.sha256(s.encode()).hexdigest()[:n]
def mac_id(mac, at): return "%013d" % at + "-" + hexs(f"mac:{mac}", 10)
def request_mark(page, rid): return hexs(f"{page}:{rid}", 8)
def answer_mark(page, q, at): return hexs(f"{page}:{q}:{at}", 8)
def page_mark(page): return hexs(f"page:{page}", 12)


def marks_of(text):
    """'v1' 뒤에 8자씩 이어 붙인 표. 표가 아직 없으면 None."""
    if not isinstance(text, str) or not text.startswith("v1"):
        return None
    return {text[2:][i:i + 8] for i in range(0, (len(text) - 2) // 8 * 8, 8)}


def entries(name, kind, tree):
    """(번호, 표, 시각, 값) 목록, 새것부터. 질문 페이지는 답이나 파일이 있는 칸만."""
    ask, out = kind == "question", []
    for i, v in tree.items():
        if not isinstance(v, dict) or not isinstance(v.get("at"), (int, float)):
            continue
        if ask and not str(v.get("answer") or "").strip() and not v.get("files"):
            continue
        at = int(v["at"])
        out.append((i, answer_mark(name, i, at) if ask else request_mark(name, i), at, v))
    return sorted(out, key=lambda e: (-e[2], e[0]))[:TOP]


def fresh(name, kind, at, tree, marks, since):
    """아직 알리지 않은 글, 오래된 것부터. 표가 없는 페이지는 알림을 켠 뒤에 만든 것만 모두 새 글로 본다."""
    known = marks_of(marks)
    if known is None:
        if at <= since:
            return []
        known = set()
    return [e for e in entries(name, kind, tree) if e[1] not in known and (kind == "question" or e[3].get("status") == "new")][::-1]


# ---- 읽기 ----
def database():
    if DB:
        return DB.rstrip("/")
    html = (ROOT / "p" / "index.html").read_text(encoding="utf-8")
    return re.search(r"var DB = '([^']*)';", html).group(1).rstrip("/")


def get(db, *parts, shallow=False):
    path = "/".join(urllib.parse.quote(str(p), safe="") for p in parts)
    with urllib.request.urlopen(f"{db}/{path}.json" + ("?shallow=true" if shallow else ""), timeout=20) as f:
        return json.loads(f.read() or b"null")


def as_dict(v): return v if isinstance(v, dict) else {}


def look(db, box, feed):
    """한 번 훑어보기 (1~3). 켜진 맥이 있거나 목록이 없으면 글자, 아니면 결과 묶음."""
    cards = as_dict(get(db, "pages", box, "answers"))
    now = int(time.time() * 1000)
    macs = []
    for key, v in cards.items():
        if not key.startswith("mac-"):
            continue
        v = as_dict(v)
        word, _, n = str(v.get("by") or "").partition(":")
        at = v.get("at")
        if not isinstance(at, (int, float)):
            continue
        if word == "jobs" and now - at < ON:
            return "맥 켜져 있음"
        if word in ("jobs", "sleep") and n.isdigit() and int(n) > 0 and SILENT <= now - at < DAY:
            macs.append((key[4:], int(at)))
    r = {"silent": 0, "pages": 0, "requests": 0, "answers": 0, "ready": False, "due": 0, "bad": 0}
    for mac, at in macs:
        try:
            if get(db, "pages", box, "requests", mac_id(mac, at), "at") is None:
                r["silent"] += 1
        except Exception as e:
            r["bad"] += 1
            print(f"맥 확인 실패 {type(e).__name__}")
    head = str(as_dict(cards.get("pages")).get("by") or "")
    if not re.fullmatch(r"since:\d+", head):
        return "목록 없음"
    since = int(head[6:])
    for name, meta in sorted(as_dict(get(db, "feed", feed)).items()):
        if not isinstance(meta, dict) or meta.get("kind") not in ("request", "question") or meta.get("legacy") is True:
            continue
        r["pages"] += 1
        try:
            kind = meta["kind"]
            made = meta.get("at") if isinstance(meta.get("at"), (int, float)) else 0
            marks = as_dict(cards.get("m_" + page_mark(name))).get("answer")
            known = marks_of(marks)
            if known is None and made <= since:
                continue
            if kind == "request":
                ids = as_dict(get(db, "pages", name, "requests", shallow=True))
                if all(request_mark(name, i) in (known or ()) for i in ids):
                    continue
            tree = as_dict(get(db, "pages", name, "requests" if kind == "request" else "answers"))
            new = fresh(name, kind, made, tree, marks, since)
            if not new:
                continue
            if kind == "request":
                r["requests"] += len(new)
            else:
                r["answers"] += len(new)
                latest = max(e[2] for e in new)
                now = int(time.time() * 1000)
                # 시계가 앞선 기기의 답은 기다리지 않음 (맥·폰과 같게)
                if latest > now or now >= latest + QUIET:
                    r["ready"] = True
                else:
                    r["due"] = max(r["due"], latest + QUIET)
        except Exception as e:  # 한 페이지가 실패해도 다른 페이지는 본다
            r["bad"] += 1
            print(f"페이지 읽기 실패 {type(e).__name__}")
    return r


# ---- 보내기 (약속 4) ----
def b64(b): return base64.urlsafe_b64encode(b).rstrip(b"=")


def token(sender):
    """서비스 계정 열쇠로 서명해 접근 토큰을 받는다. 열쇠 파일은 나만 읽게 잠깐 만들고 지운다."""
    now = int(time.time())
    head = b64(json.dumps({"alg": "RS256", "typ": "JWT"}).encode())
    claim = b64(json.dumps({"iss": sender["sender"], "scope": "https://www.googleapis.com/auth/firebase.messaging",
                            "aud": "https://oauth2.googleapis.com/token", "iat": now, "exp": now + 3600}).encode())
    fd, path = tempfile.mkstemp(suffix=".pem")  # mkstemp 은 0600 으로 만든다
    try:
        with os.fdopen(fd, "w") as f:
            f.write(sender["pem"])
        sig = subprocess.run(["openssl", "dgst", "-sha256", "-sign", path], input=head + b"." + claim, capture_output=True, check=True).stdout
    finally:
        os.remove(path)
    data = urllib.parse.urlencode({"grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
                                   "assertion": (head + b"." + claim + b"." + b64(sig)).decode()}).encode()
    with urllib.request.urlopen(TOKEN_URL, data, timeout=20) as f:
        return json.loads(f.read())["access_token"]


def wake(sender, topic):
    """폰을 깨우는 푸시 한 통. 서버 오류(5xx)나 연결 오류면 한 번만 다시 보낸다."""
    message = {"message": {"topic": topic, "data": {"i": "wake"},
                           "android": {"priority": "HIGH", "ttl": "86400s", "collapse_key": "wake"}}}
    r = urllib.request.Request(f"{FCM_URL}/v1/projects/{urllib.parse.quote(sender['project'], safe='')}/messages:send",
                               data=json.dumps(message).encode(), method="POST",
                               headers={"Authorization": "Bearer " + token(sender), "Content-Type": "application/json"})
    for last in (False, True):
        try:
            with urllib.request.urlopen(r, timeout=20) as f:
                f.read()
            return
        except urllib.error.HTTPError as e:
            if last or e.code < 500:
                raise
        except Exception:
            if last:
                raise
        time.sleep(RETRY)


def run(dry, force=False):
    box, topic, raw = (os.environ.get(k, "").strip() for k in ("TAE_BOX", "TAE_TOPIC", "TAE_SENDER"))
    if not (box and topic and raw):
        print("알림 설정 없음")
        return 0
    if force:
        wake(json.loads(raw), topic)
        print("시험으로 깨움")
        return 0
    feed = os.environ.get("QP_FEED", "").strip()
    if not feed:
        print("알림 목록 열쇠 없음")
        return 1
    db = database()
    r = look(db, box, feed)
    bad = 0
    # 덜 묶인 답만 있으면 기다렸다가 처음부터 한 번 더
    if isinstance(r, dict) and r["due"] and not (r["ready"] or r["requests"] or r["silent"]):
        wait = min(max(r["due"] / 1000 - time.time(), 0) + 1, MAX_WAIT)
        if dry:
            print(f"새 답 {r['answers']}개, {wait:.0f}초 뒤 다시 볼 것 (보기: 안 기다림)")
            return 1 if r["bad"] else 0
        print(f"새 답 {r['answers']}개, 더 오는지 기다림", flush=True)
        bad = r["bad"]
        time.sleep(wait)
        r = look(db, box, feed)
    if isinstance(r, str):
        print(r)
        return 1 if bad else 0
    bad += r["bad"]
    line = f"페이지 {r['pages']}개, 새 글 {r['requests'] + r['answers']}개"
    if r["silent"]:
        line += f", 소식 없는 맥 {r['silent']}대"
    if not (r["ready"] or r["requests"] or r["silent"]):
        line += ", 답 더 기다림" if r["due"] else ", 깨울 것 없음"
    elif dry:
        line += ", 깨울 것 (보기: 안 보냄)"
    else:
        wake(json.loads(raw), topic)
        line += ", 깨움"
    print(line + (f", 실패 {bad}곳" if bad else ""))
    return 1 if bad else 0


def selftest():
    """맥·폰과 같은 번호를 내는지 (값은 Tae Wireless 의 docs/알림 시험값.json)."""
    page, at = "testPageName01", 1766380000123
    assert request_mark(page, "abcDEF12345678") == "c537e249"
    assert answer_mark(page, "q1", at) == "f9aef97e"
    assert answer_mark(page, "q2", at + 7) == "43d110c6"
    assert page_mark(page) == "84e5381e7978"
    print("번호 시험 통과")


def main():
    if "시험" in sys.argv[1:]:
        selftest()
        return
    try:
        code = run("보기" in sys.argv[1:], "깨우기" in sys.argv[1:])
    except Exception as e:  # 오류 글에는 주소가 섞일 수 있어 종류만 찍는다
        print(f"실패 {type(e).__name__}")
        code = 1
    sys.exit(code)


if __name__ == "__main__":
    main()
