"""PC Parts Inventory - sync server.

A small companion server that stores your PC builds so every copy of the app
(desktop, laptop, ...) sees the same builds. Standard library only.

Run:     SYNC_TOKEN=change-me python sync_server.py
Docker:  see docker-compose.yml / README.md

Environment variables
  SYNC_TOKEN   shared secret the apps must send (strongly recommended)
  DATA_DIR     where sync.db and the builds/ folder of .pcbuild files go (default ./data, /data in Docker)
  PORT         port to listen on (default 8765)
  HOST         address to bind (default 0.0.0.0)

API (JSON; send "Authorization: Bearer <SYNC_TOKEN>")
  GET    /api/health                  -> {"app": ..., "api": 1}            (no token needed)
  GET    /api/builds                  -> {"builds": [{uid, name, rev, deleted, updated_at, part_count}]}
  GET    /api/builds/<uid>            -> {uid, rev, deleted, updated_at, build}
  PUT    /api/builds/<uid>            body {base_rev, updated_at, build, force?} -> {rev} | 409 {rev}
  DELETE /api/builds/<uid>?base_rev=N -> {rev} | 409 {rev}
  GET    /api/shared/<name>           -> {name, rev, updated_at, doc}   (rev null if never saved)
  PUT    /api/shared/<name>           body {base_rev, updated_at, doc, force?} -> {rev} | 409 {rev}
         Shared settings for every app; "fields" holds the custom field definitions.
  GET    /api/scan-script             -> the hardware scan script for the Unraid host (text, bash)
  POST   /api/scans                   body: the script's output (text) -> {id}
  GET    /api/scans                   -> {"scans": [{id, host, received_at, size}]}  (newest first)
  GET    /api/scans/<id>              -> {id, host, received_at, text}
         The app's "Scan Unraid Server" gives you a command to run on the server; its scan lands here.
The web page at / lists the builds and lets you download them (browser asks for the token as password).
"""

import base64
import hmac
import html
import json
import os
import re
import sqlite3
import secrets
import sys
import threading
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urlparse

APP_ID = "pc-parts-inventory-sync"
API_VERSION = 3  # 2: /api/shared  3: /api/scans
KEEP_SCANS = 20
SCAN_ID_RE = re.compile(r"^[0-9]{8}T[0-9]{6}Z-[0-9a-f]{6}$")
SCAN_SCRIPT = Path(__file__).resolve().parent / "scan_unraid.sh"
BUILD_FILE_FORMAT = "pc-parts-inventory-build"
MAX_BODY = 5 * 1024 * 1024
UID_RE = re.compile(r"^[A-Za-z0-9-]{8,64}$")
SHARED_RE = re.compile(r"^[a-z_]{1,32}$")

TOKEN = os.environ.get("SYNC_TOKEN", "")
DATA_DIR = Path(os.environ.get("DATA_DIR", Path(__file__).resolve().parent / "data"))
WRITE_LOCK = threading.Lock()


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def safe_filename(name):
    return re.sub(r'[\\/:*?"<>|\x00-\x1f]+', "_", name).strip(" .") or "build"


class Store:
    def __init__(self, data_dir):
        self.data_dir = Path(data_dir)
        self.files_dir = self.data_dir / "builds"
        self.files_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = self.data_dir / "sync.db"
        with self.connect() as c:
            c.execute("""CREATE TABLE IF NOT EXISTS builds (
                uid TEXT PRIMARY KEY,
                name TEXT NOT NULL DEFAULT '',
                rev INTEGER NOT NULL,
                deleted INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT,
                doc TEXT,
                filename TEXT)""")
            c.execute("""CREATE TABLE IF NOT EXISTS shared (
                name TEXT PRIMARY KEY, rev INTEGER NOT NULL, updated_at TEXT, doc TEXT)""")

    # ---- hardware scans (text files in scans/, newest KEEP_SCANS kept)
    @property
    def scan_dir(self):
        d = self.data_dir / "scans"
        d.mkdir(parents=True, exist_ok=True)
        return d

    @staticmethod
    def scan_host(text):
        m = re.search(r"^#PCSCAN-SECTION hostname\n([^\n#]+)", text, re.M)
        return m.group(1).strip()[:64] if m else ""

    def add_scan(self, text):
        sid = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + secrets.token_hex(3)
        with WRITE_LOCK:
            (self.scan_dir / f"{sid}.txt").write_text(text, encoding="utf-8")
            for old in sorted(self.scan_dir.glob("*.txt"), reverse=True)[KEEP_SCANS:]:
                old.unlink(missing_ok=True)
        return sid

    def scans(self):
        out = []
        for f in sorted(self.scan_dir.glob("*.txt"), reverse=True):
            text = f.read_text(encoding="utf-8", errors="replace")
            stamp = f.stem.split("-")[0]
            out.append({"id": f.stem, "host": self.scan_host(text), "size": len(text),
                        "received_at": datetime.strptime(stamp, "%Y%m%dT%H%M%SZ")
                        .replace(tzinfo=timezone.utc).isoformat(timespec="seconds")})
        return out

    def get_scan(self, sid):
        if not SCAN_ID_RE.match(sid or ""):
            return None
        f = self.scan_dir / f"{sid}.txt"
        if not f.exists():
            return None
        info = next((s for s in self.scans() if s["id"] == sid), {})
        return {**info, "text": f.read_text(encoding="utf-8", errors="replace")}

    def get_shared(self, name):
        with self.connect() as c:
            r = c.execute("SELECT * FROM shared WHERE name = ?", (name,)).fetchone()
        if r is None:
            return {"name": name, "rev": None, "updated_at": None, "doc": None}
        return {"name": name, "rev": r["rev"], "updated_at": r["updated_at"], "doc": json.loads(r["doc"])}

    def put_shared(self, name, doc, updated_at, base_rev, force=False):
        with WRITE_LOCK, self.connect() as c:
            cur = c.execute("SELECT rev FROM shared WHERE name = ?", (name,)).fetchone()
            cur_rev = cur["rev"] if cur else None
            if not force and cur_rev != base_rev:
                return False, cur_rev
            rev = (cur_rev or 0) + 1
            c.execute("INSERT OR REPLACE INTO shared (name, rev, updated_at, doc) VALUES (?, ?, ?, ?)",
                      (name, rev, updated_at or now(), json.dumps(doc)))
            return True, rev

    def connect(self):
        c = sqlite3.connect(self.db_path, timeout=10)
        c.row_factory = sqlite3.Row
        return c

    @staticmethod
    def _meta(r):
        doc = json.loads(r["doc"]) if r["doc"] else {}
        return {"uid": r["uid"], "name": r["name"], "rev": r["rev"], "deleted": bool(r["deleted"]),
                "updated_at": r["updated_at"], "part_count": len(doc.get("parts") or [])}

    def list(self):
        with self.connect() as c:
            return [self._meta(r) for r in c.execute("SELECT * FROM builds ORDER BY name COLLATE NOCASE")]

    def get(self, uid):
        with self.connect() as c:
            return c.execute("SELECT * FROM builds WHERE uid = ?", (uid,)).fetchone()

    def put(self, uid, build, updated_at, base_rev, force=False):
        """Returns (ok, rev). Not ok means base_rev was stale (someone else changed it first)."""
        with WRITE_LOCK, self.connect() as c:
            cur = c.execute("SELECT rev, filename FROM builds WHERE uid = ?", (uid,)).fetchone()
            cur_rev = cur["rev"] if cur else None
            if not force and cur_rev != base_rev:
                return False, cur_rev
            rev = (cur_rev or 0) + 1
            build = {**build, "uid": uid}
            filename = self._write_file(uid, build, cur["filename"] if cur else None, c)
            c.execute("INSERT OR REPLACE INTO builds (uid, name, rev, deleted, updated_at, doc, filename) "
                      "VALUES (?, ?, ?, 0, ?, ?, ?)",
                      (uid, str(build.get("name") or ""), rev, updated_at or now(), json.dumps(build), filename))
            return True, rev

    def delete(self, uid, base_rev, force=False):
        with WRITE_LOCK, self.connect() as c:
            cur = c.execute("SELECT rev, deleted, filename FROM builds WHERE uid = ?", (uid,)).fetchone()
            if cur is None:
                return True, None
            if cur["deleted"]:
                return True, cur["rev"]
            if not force and cur["rev"] != base_rev:
                return False, cur["rev"]
            self._remove_file(cur["filename"])
            rev = cur["rev"] + 1
            # Keep a tombstone so other apps learn the build was deleted.
            c.execute("UPDATE builds SET rev = ?, deleted = 1, doc = NULL, filename = NULL, updated_at = ? "
                      "WHERE uid = ?", (rev, now(), uid))
            return True, rev

    # .pcbuild files in DATA_DIR/builds - a readable mirror you can browse on the share / open in the app.
    def _write_file(self, uid, build, old_name, c):
        base = safe_filename(str(build.get("name") or "build"))
        name = f"{base}.pcbuild"
        taken = c.execute("SELECT 1 FROM builds WHERE filename = ? AND uid != ?", (name, uid)).fetchone()
        if taken:
            name = f"{base} [{uid[:8]}].pcbuild"
        doc = {"format": BUILD_FILE_FORMAT, "version": 1, "exported": now(), **build}
        tmp = self.files_dir / f".{uid}.tmp"
        tmp.write_text(json.dumps(doc, indent=2), encoding="utf-8")
        os.replace(tmp, self.files_dir / name)
        if old_name and old_name != name:
            self._remove_file(old_name)
        return name

    def _remove_file(self, name):
        if name:
            try:
                (self.files_dir / name).unlink()
            except FileNotFoundError:
                pass


def valid_build(build):
    return (isinstance(build, dict) and build.get("format") == BUILD_FILE_FORMAT
            and isinstance(build.get("parts"), list))


class Handler(BaseHTTPRequestHandler):
    store = None
    token = ""
    server_version = "PCPartsSync/1"

    # ---- plumbing
    def log_message(self, fmt, *args):
        if self.path == "/api/health":  # Docker health checks would flood the log
            return
        sys.stderr.write(f"{self.address_string()} [{now()}] {fmt % args}\n")

    def send_json(self, status, obj):
        body = json.dumps(obj).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def send_body(self, status, body, ctype, extra=None):
        body = body.encode() if isinstance(body, str) else body
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def authorized(self):
        if not self.token:
            return True
        auth = self.headers.get("Authorization", "")
        given = ""
        if auth.startswith("Bearer "):
            given = auth[7:].strip()
        elif auth.startswith("Basic "):  # browsers: any username, the token as password
            try:
                given = base64.b64decode(auth[6:]).decode().partition(":")[2]
            except (ValueError, UnicodeDecodeError):
                pass
        return hmac.compare_digest(given.encode(), self.token.encode())

    def deny(self, web=False):
        if web:
            self.send_body(401, "Login with any username and your sync token as the password.", "text/plain",
                           {"WWW-Authenticate": 'Basic realm="PC Parts Inventory Sync"'})
        else:
            self.send_json(401, {"error": "bad or missing token"})

    def read_json(self):
        length = int(self.headers.get("Content-Length") or 0)
        if length > MAX_BODY:
            raise ValueError("body too large")
        try:
            return json.loads(self.rfile.read(length) or b"{}")
        except json.JSONDecodeError as e:
            raise ValueError(f"bad JSON: {e}") from e

    def route(self):
        url = urlparse(self.path)
        parts = [p for p in url.path.split("/") if p]
        return url, parts

    # ---- methods
    def do_GET(self):
        url, parts = self.route()
        if parts == ["api", "health"]:
            return self.send_json(200, {"app": APP_ID, "api": API_VERSION, "auth": bool(self.token)})
        if parts[:1] == ["api"]:
            if not self.authorized():
                return self.deny()
            if parts == ["api", "builds"]:
                return self.send_json(200, {"builds": self.store.list(), "server_time": now()})
            if parts == ["api", "scan-script"]:
                try:
                    return self.send_body(200, SCAN_SCRIPT.read_text(encoding="utf-8"), "text/x-shellscript; charset=utf-8")
                except OSError:
                    return self.send_json(404, {"error": "scan script missing from the server"})
            if parts == ["api", "scans"]:
                return self.send_json(200, {"scans": self.store.scans()})
            if len(parts) == 3 and parts[1] == "scans":
                scan = self.store.get_scan(parts[2])
                if scan is None:
                    return self.send_json(404, {"error": "no such scan"})
                return self.send_json(200, scan)
            if len(parts) == 3 and parts[1] == "shared" and SHARED_RE.match(parts[2]):
                return self.send_json(200, self.store.get_shared(parts[2]))
            if len(parts) == 3 and parts[1] == "builds":
                r = self.store.get(parts[2])
                if r is None:
                    return self.send_json(404, {"error": "no such build"})
                return self.send_json(200, {"uid": r["uid"], "rev": r["rev"], "deleted": bool(r["deleted"]),
                                            "updated_at": r["updated_at"],
                                            "build": json.loads(r["doc"]) if r["doc"] else None})
            return self.send_json(404, {"error": "not found"})
        if not self.authorized():
            return self.deny(web=True)
        if not parts:
            return self.send_body(200, self.index_page(), "text/html; charset=utf-8")
        if len(parts) == 2 and parts[0] == "download":
            r = self.store.get(parts[1])
            if r is None or r["deleted"]:
                return self.send_body(404, "Not found", "text/plain")
            doc = {"format": BUILD_FILE_FORMAT, "version": 1, "exported": now(), **json.loads(r["doc"])}
            fname = r["filename"] or "build.pcbuild"
            return self.send_body(200, json.dumps(doc, indent=2), "application/json", {
                "Content-Disposition": f"attachment; filename*=UTF-8''{quote(fname)}"})
        return self.send_body(404, "Not found", "text/plain")

    def do_PUT(self):
        url, parts = self.route()
        if not self.authorized():
            return self.deny()
        if len(parts) == 3 and parts[:2] == ["api", "shared"] and SHARED_RE.match(parts[2]):
            try:
                body = self.read_json()
            except ValueError as e:
                return self.send_json(400, {"error": str(e)})
            if "doc" not in body:
                return self.send_json(400, {"error": "missing doc"})
            ok, rev = self.store.put_shared(parts[2], body["doc"], body.get("updated_at"), body.get("base_rev"),
                                            bool(body.get("force")))
            return self.send_json(200 if ok else 409, {"rev": rev})
        if len(parts) != 3 or parts[:2] != ["api", "builds"] or not UID_RE.match(parts[2]):
            return self.send_json(404, {"error": "not found"})
        try:
            body = self.read_json()
        except ValueError as e:
            return self.send_json(400, {"error": str(e)})
        build = body.get("build")
        if not valid_build(build):
            return self.send_json(400, {"error": "not a PC Parts Inventory build"})
        ok, rev = self.store.put(parts[2], build, body.get("updated_at"), body.get("base_rev"),
                                 bool(body.get("force")))
        self.send_json(200 if ok else 409, {"rev": rev})

    def do_POST(self):
        url, parts = self.route()
        if not self.authorized():
            return self.deny()
        if parts != ["api", "scans"]:
            return self.send_json(404, {"error": "not found"})
        length = int(self.headers.get("Content-Length") or 0)
        if length > MAX_BODY:
            return self.send_json(413, {"error": "scan too large"})
        text = self.rfile.read(length).decode("utf-8", "replace")
        if not text.lstrip().startswith("#PCSCAN-RAW"):
            return self.send_json(400, {"error": "not a PC Parts Inventory scan"})
        return self.send_json(200, {"id": self.store.add_scan(text)})

    def do_DELETE(self):
        url, parts = self.route()
        if not self.authorized():
            return self.deny()
        if len(parts) != 3 or parts[:2] != ["api", "builds"]:
            return self.send_json(404, {"error": "not found"})
        q = parse_qs(url.query)
        try:
            base_rev = int(q["base_rev"][0]) if "base_rev" in q else None
        except ValueError:
            return self.send_json(400, {"error": "bad base_rev"})
        ok, rev = self.store.delete(parts[2], base_rev, q.get("force", ["0"])[0] == "1")
        self.send_json(200 if ok else 409, {"rev": rev})

    # ---- web page
    def index_page(self):
        rows = []
        with self.store.connect() as c:
            for r in c.execute("SELECT * FROM builds WHERE deleted = 0 ORDER BY name COLLATE NOCASE"):
                doc = json.loads(r["doc"])
                ps = doc.get("parts") or []
                total = sum((p.get("price") or 0) * (p.get("quantity") or 1) for p in ps)
                rows.append(
                    f"<tr><td><b>{html.escape(r['name'])}</b><br><small>{html.escape(doc.get('description') or '')}"
                    f"</small></td><td class=n>{len(ps)}</td><td class=n>${total:,.2f}</td>"
                    f"<td>{html.escape((r['updated_at'] or '')[:16].replace('T', ' '))}</td>"
                    f"<td><a href='/download/{quote(r['uid'])}'>Download .pcbuild</a></td></tr>")
        body = "".join(rows) or "<tr><td colspan=5>No builds synced yet.</td></tr>"
        warn = "" if self.token else "<p class=warn>No SYNC_TOKEN is set - anyone on your network can read and change these builds.</p>"
        return f"""<!DOCTYPE html><html><head><meta charset="utf-8"><title>PC Parts Inventory Sync</title>
<meta name="viewport" content="width=device-width, initial-scale=1">
<style>body{{font-family:system-ui,sans-serif;margin:2rem auto;max-width:900px;padding:0 1rem;color:#222}}
table{{border-collapse:collapse;width:100%}}th,td{{text-align:left;padding:.5rem;border-bottom:1px solid #ddd;vertical-align:top}}
.n{{text-align:right}}small{{color:#666}}a{{color:#005fb8}}.warn{{background:#fff4ce;padding:.6rem;border-radius:6px}}</style>
</head><body><h1>PC Parts Inventory Sync</h1>{warn}
<p>{len(rows)} build(s) on this server. The same files are in the <code>builds</code> folder of the data directory.</p>
<table><tr><th>Build</th><th class=n>Parts</th><th class=n>Total</th><th>Last change (UTC)</th><th></th></tr>{body}</table>
</body></html>"""


def make_server(host="0.0.0.0", port=8765, data_dir=DATA_DIR, token=TOKEN):
    handler = type("BoundHandler", (Handler,), {"store": Store(data_dir), "token": token})
    return ThreadingHTTPServer((host, port), handler)


def drop_privileges():
    """If started as root with PUID/PGID set (the Unraid convention), own the data and run as that user."""
    puid, pgid = os.environ.get("PUID"), os.environ.get("PGID")
    if not puid or not hasattr(os, "getuid") or os.getuid() != 0:
        return
    uid, gid = int(puid), int(pgid or puid)
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    for root, dirs, files in os.walk(DATA_DIR):
        for name in [root, *(os.path.join(root, n) for n in dirs + files)]:
            os.chown(name, uid, gid)
    os.setgroups([])
    os.setgid(gid)
    os.setuid(uid)
    os.umask(0o002)


def main():
    host = os.environ.get("HOST", "0.0.0.0")
    port = int(os.environ.get("PORT", "8765"))
    drop_privileges()
    srv = make_server(host, port, DATA_DIR)
    print(f"PC Parts Inventory sync server on http://{host}:{port}  (data: {DATA_DIR})", flush=True)
    if not TOKEN:
        print("WARNING: SYNC_TOKEN is not set - anyone who can reach this port can read/change your builds.",
              flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
