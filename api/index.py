import json
import os
import re
import sqlite3
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from flask import Flask, Response, jsonify, request

app = Flask(__name__)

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
    return jsonify(ok=True)
