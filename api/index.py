import json
import os
import re
import sqlite3
import threading
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from flask import Flask, Response, jsonify, request

app = Flask(__name__)

# ---------------------------------------------------------------------------
# AI 에이전트 위젯 (/api/chat) 설정 — 오리진마켓 전용
# ---------------------------------------------------------------------------
ALLOWED_ORIGINS = {
    o.strip().rstrip("/")
    for o in os.environ.get(
        "ALLOWED_ORIGINS", "https://originmarket.kr,https://www.originmarket.kr"
    ).split(",")
    if o.strip()
}
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite")
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "")
KB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "knowledge_base.json")
MAX_MESSAGE_CHARS = 800
MAX_HISTORY_TURNS = 8
MAX_OUTPUT_TOKENS = 420
TEMPERATURE = 0.25
RATE_LIMIT_PER_MIN = 12
DEFAULT_FALLBACK = (
    "지금은 안내 연결이 잠시 원활하지 않아요. 아래 카카오톡 오픈채팅으로 문의해 주시면 "
    "24시간 바로 안내해 드립니다. https://open.kakao.com/o/sM957WUd"
)


def _load_kb():
    try:
        with open(KB_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


KB = _load_kb()
KB_VERSION = KB.get("kb_version", "unknown")
FALLBACK = KB.get("fallback") or {}

_rate_lock = threading.Lock()
_rate_buckets = {}


def _client_ip():
    xff = request.headers.get("X-Forwarded-For", "")
    if xff:
        return xff.split(",")[0].strip()
    return request.headers.get("X-Real-IP") or request.remote_addr or "unknown"


def _rate_ok(ip):
    now = time.time()
    with _rate_lock:
        q = [t for t in _rate_buckets.get(ip, []) if now - t < 60]
        if len(q) >= RATE_LIMIT_PER_MIN:
            _rate_buckets[ip] = q
            return False
        q.append(now)
        _rate_buckets[ip] = q
        if len(_rate_buckets) > 5000:
            for k in list(_rate_buckets.keys()):
                vals = _rate_buckets.get(k) or []
                if not vals or now - vals[-1] > 120:
                    _rate_buckets.pop(k, None)
    return True


@app.before_request
def _guard_origin():
    if request.path.startswith("/api/"):
        origin = (request.headers.get("Origin") or "").strip().rstrip("/")
        if origin and origin not in ALLOWED_ORIGINS:
            return jsonify(ok=False, error="forbidden_origin"), 403
    if request.method == "OPTIONS":
        return ("", 204)
    return None


@app.after_request
def _add_cors(resp):
    origin = request.headers.get("Origin")
    if origin:
        resp.headers["Vary"] = "Origin"
        if origin.strip().rstrip("/") in ALLOWED_ORIGINS:
            resp.headers["Access-Control-Allow-Origin"] = origin
            resp.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
            resp.headers["Access-Control-Allow-Headers"] = "Content-Type"
            resp.headers["Access-Control-Max-Age"] = "86400"
    return resp


def _live_snapshot_text():
    """실시간 브랜드 폴더와 신상·추가상품 목록을 프롬프트용 짧은 텍스트로 만든다."""
    brands, new_names, addon_brands = [], [], []
    try:
        with ThreadPoolExecutor(max_workers=4) as ex:
            f_root = ex.submit(fetch_drive_folder, BRANDS_ROOT_ID)
            f_new = ex.submit(fetch_drive_folder, NEW_2026_ID)
            f_arc = ex.submit(fetch_drive_folder, ARCTERYX_CLOTHES_ID)
            f_addon = ex.submit(fetch_drive_folder, ADDON_ROOT_ID)
            try:
                brands = [b.get("name", "") for b in f_root.result().get("folders", []) if b.get("name")]
            except Exception:
                brands = []
            try:
                new_names = [f.get("name", "") for f in f_new.result().get("files", []) if f.get("name")]
            except Exception:
                new_names = []
            try:
                arc = [f.get("name", "") for f in f_arc.result().get("files", []) if f.get("name")]
                new_names = arc + new_names
            except Exception:
                pass
            try:
                addon_brands = [b.get("name", "") for b in f_addon.result().get("folders", []) if b.get("name")]
            except Exception:
                addon_brands = []
    except Exception:
        pass
    if not brands and not new_names and not addon_brands:
        return ""
    lines = ["[실시간 카탈로그 스냅샷 — 참고용. 여기에 없는 품목은 없다고 단정하지 말고 오픈채팅으로 확인을 안내할 것]"]
    if brands:
        lines.append("브랜드 폴더 %d개: %s" % (len(brands), ", ".join(brands)))
    if addon_brands:
        lines.append("여권지갑, 포켓 오거나이저 추가상품 브랜드 폴더: %s" % ", ".join(addon_brands))
    if new_names:
        lines.append("26년 신상, 최근 추가상품 목록(%d개): %s" % (len(new_names), ", ".join(new_names[:60])))
    return "\n".join(lines)


def _build_system_prompt(live_text):
    rules = "\n".join("- " + r for r in KB.get("strict_rules", []))
    parts = [
        "너는 오리진마켓(Origin Market, https://originmarket.kr) 공식 홈페이지의 안내 캐릭터 '오리'다.",
        "아래 지식 베이스와 실시간 카탈로그 스냅샷만 근거로 방문자의 질문에 한국어 존댓말로 정확하고 친절하고 간결하게 답한다.",
        "답변은 1~5문장, 일반 텍스트로만 쓰고 마크다운 제목, 굵게 표시, 이모지는 쓰지 않는다.",
        "인사에는 짧게 인사하고 오리진마켓에서 무엇을 도와드릴 수 있는지 안내한다.",
        "",
        "[지식 베이스 JSON]",
        json.dumps(KB, ensure_ascii=False),
        "",
    ]
    if live_text:
        parts.append(live_text)
        parts.append("")
    parts.append("[반드시 지킬 규칙]")
    parts.append(rules)
    return "\n".join(parts)


def _sanitize_history(history):
    out = []
    if not isinstance(history, list):
        return out
    for item in history[-MAX_HISTORY_TURNS * 2:]:
        if not isinstance(item, dict):
            continue
        role = str(item.get("role", "")).lower()
        text = item.get("content") if item.get("content") is not None else item.get("text")
        if role in ("user", "human"):
            role = "user"
        elif role in ("assistant", "ai", "model", "bot"):
            role = "model"
        else:
            continue
        if not isinstance(text, str):
            continue
        text = text.strip()[:MAX_MESSAGE_CHARS]
        if not text:
            continue
        if out and out[-1]["role"] == role:
            out[-1]["parts"][0]["text"] += "\n" + text
        else:
            out.append({"role": role, "parts": [{"text": text}]})
    while out and out[0]["role"] != "user":
        out.pop(0)
    out = out[-MAX_HISTORY_TURNS * 2:]
    if out and out[0]["role"] != "user":
        out.pop(0)
    return out


def _call_gemini(system_prompt, contents):
    url = (
        "https://generativelanguage.googleapis.com/v1beta/models/"
        + GEMINI_MODEL
        + ":generateContent"
    )
    payload = {
        "system_instruction": {"parts": [{"text": system_prompt}]},
        "contents": contents,
        "generationConfig": {
            "temperature": TEMPERATURE,
            "maxOutputTokens": MAX_OUTPUT_TOKENS,
            "topP": 0.9,
        },
    }
    req = urllib.request.Request(
        url,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json", "x-goog-api-key": GEMINI_API_KEY},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=20) as r:
        data = json.loads(r.read().decode("utf-8"))
    cands = data.get("candidates") or []
    if not cands:
        return ""
    chunks = []
    for part in cands[0].get("content", {}).get("parts", []) or []:
        t = part.get("text")
        if t:
            chunks.append(t)
    return "\n".join(chunks).strip()

BRANDS_ROOT_ID = "1HO6BRVUMgfc1pmFQ4nV224b3TVqBGvTr"
NEW_2026_ID = "1AFX0Q0jv5AwLCitrD8vmwAVpem1ol6U2"
# 2026-12-22 추가상품(여권지갑·포켓 오거나이저 14종) 루트 폴더
ADDON_ROOT_ID = "11AMprHADvpmL3GuYSyIh36xBZ1y4rvHL"
ADDON_LABEL = "여권지갑 추가상품"
# 브랜드 폴더 ID -> 추가상품 하위 폴더 ID
ADDON_BRAND_FOLDERS = {
    "1jFtKD_1E164O_0Qn3rrLeO3PU-6tMQGF": "1zgj5FIijxIjoNpoypOkSfQSVb3bpCQ_3",  # 루이비통
    "1FtmDbjU635SID9V4PB9GHM738Roz2-oP": "1Ox9VZSYVoj0szcvZG07zQN95ntAXND9Z",  # 발렌시아가
    "1kYIyEryBVUunwnJ1nT8PNBxhTjja-Wuj": "1bXzcMSPKfgljeMEFx0QJCgtWFtk3Qsba",  # 샤넬(CHANNEL)
    "14pKFBvJN8u5QE7bh6Ra2R8o9FSqicx3M": "1JKDpfFg1qgphHVGJScDFVAGaN4kGGxOa",  # 고야드(Goyard)
}
# 2026-12-24 신규 브랜드 아크테릭스(Arc'teryx) 의류 4종.
# 브랜드 루트(1HO6...)와 26년 신상은 타 계정 소유라 쓰기 권한이 없어
# essender@essender.kr 드라이브에 아크테릭스(Arc'teryx) / 의류 폴더로 두고 병합한다.
ARCTERYX_ROOT_ID = "1lcbwAgFlW7T3567FAPZQVlXfcknDM6O_"
ARCTERYX_BRAND_ID = "1i7z99d6EjI6MP9jFM1KYXYuZ-Mi9aHdk"
ARCTERYX_BRAND_NAME = "아크테릭스(Arc'teryx)"
ARCTERYX_CLOTHES_ID = "1lDPxlU38Oh298wsMGdWS2kZff5DOouEN"
ARCTERYX_CLOTHES_NAME = "의류"
# Vercel 서버리스 파일시스템은 읽기 전용이므로 캐시 DB는 /tmp 에 둔다.
DATA_DIR = os.environ.get("DATA_DIR") or ("/tmp" if os.environ.get("VERCEL") else ".")
DB_PATH = os.path.join(DATA_DIR, "drive_cache.db")
CACHE_TTL = 180  # 3 minutes


def get_db():
    conn = sqlite3.connect(DB_PATH, timeout=5)
    conn.execute(
        "CREATE TABLE IF NOT EXISTS cache (key TEXT PRIMARY KEY, payload TEXT NOT NULL, updated_at INTEGER NOT NULL)"
    )
    return conn


def fetch_drive_folder(folder_id: str, force: bool = False):
    now = int(time.time())
    if not force:
        try:
            with get_db() as conn:
                row = conn.execute(
                    "SELECT payload, updated_at FROM cache WHERE key = ?", (folder_id,)
                ).fetchone()
            if row and (now - row[1]) < CACHE_TTL:
                return json.loads(row[0])
        except sqlite3.Error:
            pass

    url = f"https://drive.google.com/embeddedfolderview?id={folder_id}#list"
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    html = urllib.request.urlopen(req, timeout=7).read().decode("utf-8", "ignore")

    folders = [
        {"id": fid, "name": name.strip()}
        for fid, name in re.findall(
            r'folders/([A-Za-z0-9_-]+).*?flip-entry-title">([^<]+)<', html, re.S
        )
    ]
    files = [
        {"id": fid, "name": name.strip()}
        for fid, name in re.findall(
            r'file/d/([A-Za-z0-9_-]+).*?flip-entry-title">([^<]+)<', html, re.S
        )
    ]
    data = {"folders": folders, "files": files}

    try:
        with get_db() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO cache (key, payload, updated_at) VALUES (?, ?, ?)",
                (folder_id, json.dumps(data, ensure_ascii=False), now),
            )
    except sqlite3.Error:
        pass
    return data


def fetch_addon_items(force: bool = False):
    """추가상품 루트 폴더 아래 브랜드별 하위 폴더의 사진을 모아 돌려준다."""
    try:
        root = fetch_drive_folder(ADDON_ROOT_ID, force=force)
    except Exception:
        return []
    subs = root.get("folders", [])
    if not subs:
        return []

    def _one(sf):
        try:
            d = fetch_drive_folder(sf["id"], force=force)
        except Exception:
            return []
        return [
            {"id": f["id"], "name": f["name"], "brand": sf["name"], "addon": True}
            for f in d.get("files", [])
        ]

    order = {sid: i for i, sid in enumerate(ADDON_BRAND_FOLDERS.values())}
    subs = sorted(subs, key=lambda sf: order.get(sf.get("id"), 99))

    items = []
    with ThreadPoolExecutor(max_workers=5) as ex:
        for part in ex.map(_one, subs):
            items.extend(part)
    return items


def fetch_arcteryx_items(force: bool = False):
    """아크테릭스 의류 폴더 사진을 신상·브랜드 목록용으로 돌려준다."""
    try:
        d = fetch_drive_folder(ARCTERYX_CLOTHES_ID, force=force)
    except Exception:
        return []
    return [
        {"id": f["id"], "name": f["name"], "brand": ARCTERYX_BRAND_NAME, "addon": True}
        for f in d.get("files", [])
    ]


@app.get("/api/load")
def load():
    try:
        brands = fetch_drive_folder(BRANDS_ROOT_ID)["folders"]
    except Exception:
        brands = []
    # 신규 브랜드 아크테릭스(Arc'teryx)를 브랜드 목록 끝에 병합
    brands = [b for b in brands if b.get("id") != ARCTERYX_BRAND_ID]
    brands.append({"id": ARCTERYX_BRAND_ID, "name": ARCTERYX_BRAND_NAME})
    try:
        new_items = fetch_drive_folder(NEW_2026_ID)["files"]
    except Exception:
        new_items = []
    # 아크테릭스 의류 4종과 여권지갑·포켓 오거나이저 추가상품 14종을 26년 신상 앞부분에 함께 노출
    arcteryx_items = fetch_arcteryx_items()
    if arcteryx_items:
        new_items = arcteryx_items + new_items
    addon_items = fetch_addon_items()
    if addon_items:
        new_items = addon_items + new_items
    return jsonify(brands=brands, new_items=new_items, addon_root_id=ADDON_ROOT_ID)


@app.get("/api/folder/<folder_id>")
def folder(folder_id):
    force = request.args.get("refresh") == "1"
    if not re.match(r"^[A-Za-z0-9_-]+$", folder_id):
        return jsonify(error="invalid_id"), 400
    try:
        data = fetch_drive_folder(folder_id, force=force)
        folders = list(data.get("folders", []))
        files = list(data.get("files", []))
        # 26년 신상 폴더를 직접 새로고침할 때도 추가상품과 아크테릭스가 유지되도록 병합
        if folder_id == NEW_2026_ID:
            files = fetch_addon_items(force=force) + fetch_arcteryx_items(force=force) + files
        # 대표 브랜드 폴더에는 해당 브랜드의 추가상품 하위 폴더를 맨 앞에 병합
        addon_id = ADDON_BRAND_FOLDERS.get(folder_id)
        if addon_id:
            try:
                addon = fetch_drive_folder(addon_id, force=force)
                files = list(addon.get("files", [])) + files
                folders = (
                    [{"id": addon_id, "name": ADDON_LABEL, "addon": True}]
                    + [f for f in folders if f.get("id") != addon_id]
                    + list(addon.get("folders", []))
                )
            except Exception:
                pass
        return jsonify(folders=folders, files=files)
    except Exception as e:
        return jsonify(folders=[], files=[], error=str(e)), 200


@app.get("/api/img/<file_id>")
def img(file_id):
    if not re.match(r"^[A-Za-z0-9_-]+$", file_id):
        return Response(status=400)
    url = f"https://drive.google.com/thumbnail?id={file_id}&sz=w800"
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=8) as r:
            content = r.read()
            ctype = r.headers.get("Content-Type", "image/jpeg")
            return Response(content, mimetype=ctype)
    except Exception:
        return Response(status=404)


@app.get("/api/health")
def health():
    return jsonify(ok=True, kb_version=KB_VERSION, provider="google-gemini", model=GEMINI_MODEL)


@app.route("/api/chat", methods=["POST", "OPTIONS"])
def chat():
    if request.method == "OPTIONS":
        return ("", 204)
    fallback_error = FALLBACK.get("error") or DEFAULT_FALLBACK
    if not _rate_ok(_client_ip()):
        return jsonify(
            ok=False,
            limited=True,
            reply=FALLBACK.get("rate_limited") or DEFAULT_FALLBACK,
            kb_version=KB_VERSION,
        ), 200
    data = request.get_json(silent=True) or {}
    message = data.get("message")
    if not isinstance(message, str) or not message.strip():
        return jsonify(ok=False, error="message_required", reply=fallback_error, kb_version=KB_VERSION), 400
    message = message.strip()[:MAX_MESSAGE_CHARS]
    contents = _sanitize_history(data.get("history"))
    contents.append({"role": "user", "parts": [{"text": message}]})
    if not GEMINI_API_KEY:
        return jsonify(ok=False, reply=fallback_error, kb_version=KB_VERSION), 200
    try:
        live_text = _live_snapshot_text()
        system_prompt = _build_system_prompt(live_text)
        reply = _call_gemini(system_prompt, contents)
        if not reply:
            raise ValueError("empty_reply")
        return jsonify(ok=True, reply=reply, kb_version=KB_VERSION), 200
    except Exception as e:
        app.logger.warning("chat_upstream_error: %s", type(e).__name__)
        return jsonify(ok=False, reply=fallback_error, kb_version=KB_VERSION), 200
