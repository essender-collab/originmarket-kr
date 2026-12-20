import json
import os
import re
import sqlite3
import time
import urllib.request
from flask import Flask, Response, jsonify, request

app = Flask(__name__)

BRANDS_ROOT_ID = "1HO6BRVUMgfc1pmFQ4nV224b3TVqBGvTr"
NEW_2026_ID = "1AFX0Q0jv5AwLCitrD8vmwAVpem1ol6U2"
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


@app.get("/api/load")
def load():
    try:
        brands = fetch_drive_folder(BRANDS_ROOT_ID)["folders"]
    except Exception:
        brands = []
    try:
        new_items = fetch_drive_folder(NEW_2026_ID)["files"]
    except Exception:
        new_items = []
    return jsonify(brands=brands, new_items=new_items)


@app.get("/api/folder/<folder_id>")
def folder(folder_id):
    force = request.args.get("refresh") == "1"
    if not re.match(r"^[A-Za-z0-9_-]+$", folder_id):
        return jsonify(error="invalid_id"), 400
    try:
        data = fetch_drive_folder(folder_id, force=force)
        return jsonify(data)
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
