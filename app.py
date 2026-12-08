"""
media-check web app: scans media folders with checker.py and reports problem files.

Env:
  MEDIA_PATHS          comma-separated folders to scan (default /media)
  DB_PATH              SQLite results file (default /data/media_check.db)
  JOBS                 parallel checks (default 4)
  SCAN_INTERVAL_HOURS  automatic incremental scan every N hours, 0 = off (default 0)
  SCAN_ON_START        true/false, run an incremental scan when the container starts (default false)
  EXCLUDE_DIRS         comma-separated folder names to skip (default: NAS recycle bins and system folders)
"""
import csv
import io
import os
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

from flask import Flask, Response, jsonify, request, send_from_directory

import checker

MEDIA_PATHS = [p.strip() for p in os.environ.get("MEDIA_PATHS", "/media").split(",") if p.strip()]
DB_PATH = os.environ.get("DB_PATH", "/data/media_check.db")
JOBS = max(1, int(os.environ.get("JOBS", "4")))
INTERVAL_H = float(os.environ.get("SCAN_INTERVAL_HOURS", "0") or 0)
SCAN_ON_START = os.environ.get("SCAN_ON_START", "false").lower() in ("1", "true", "yes")
_excl = os.environ.get("EXCLUDE_DIRS")
EXCLUDE_DIRS = checker.EXCLUDE_DIRS if _excl is None else {d.strip() for d in _excl.split(",") if d.strip()}

app = Flask(__name__, static_folder="static")
lock = threading.Lock()
state = {"running": False, "mode": "", "found": 0, "todo": 0, "done": 0, "skipped": 0,
         "removed": 0, "started": None, "finished": None, "cancel": False, "error": None}


def db():
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    os.makedirs(os.path.dirname(DB_PATH) or ".", exist_ok=True)
    with db() as c:
        c.execute("""CREATE TABLE IF NOT EXISTS files (
            path TEXT PRIMARY KEY, size INTEGER, mtime REAL, status TEXT,
            duration REAL, issues TEXT, deep INTEGER, checked_at REAL)""")
        cols = {r["name"] for r in c.execute("PRAGMA table_info(files)")}
        for col, typ in (("kind", "TEXT"), ("dims", "TEXT")):
            if col not in cols:
                c.execute(f"ALTER TABLE files ADD COLUMN {col} {typ}")
        c.execute("UPDATE files SET kind='video' WHERE kind IS NULL")
        c.execute("CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT)")
        row = c.execute("SELECT v FROM meta WHERE k='last_finished'").fetchone()
        if row:
            state["finished"] = float(row["v"])


def save_result(conn, r, size, mtime, deep):
    conn.execute("INSERT OR REPLACE INTO files (path,size,mtime,status,duration,issues,deep,checked_at,kind,dims) "
                 "VALUES (?,?,?,?,?,?,?,?,?,?)",
                 (r["path"], size, mtime, r["status"],
                  float(r["duration_s"]) if r["duration_s"] else None,
                  "; ".join(r["issues"]), 1 if deep and r.get("kind") == "video" else 0, time.time(),
                  r.get("kind") or checker.kind_of(r["path"]), r.get("dims", "")))
    conn.commit()


def start_scan(full=False, deep=False):
    with lock:
        if state["running"]:
            return False
        state.update(running=True, mode=("deep " if deep else "") + ("full" if full else "incremental"),
                     found=0, todo=0, done=0, skipped=0, removed=0, started=time.time(),
                     cancel=False, error=None)
    threading.Thread(target=_scan, args=(full, deep), daemon=True).start()
    return True


def _scan(full, deep):
    conn = db()
    try:
        files = sorted(set(checker.find_files(MEDIA_PATHS, EXCLUDE_DIRS)))
        state["found"] = len(files)
        existing = {r["path"]: r for r in conn.execute("SELECT path,size,mtime,deep FROM files")}

        gone = set(existing) - set(files)
        conn.executemany("DELETE FROM files WHERE path=?", [(p,) for p in gone])
        conn.commit()
        state["removed"] = len(gone)

        todo = []
        for f in files:
            try:
                st = os.stat(f)
            except OSError:
                continue
            e = existing.get(f)
            unchanged = e and e["size"] == st.st_size and abs(e["mtime"] - st.st_mtime) < 1
            if not full and unchanged and (e["deep"] or not deep or checker.kind_of(f) == "image"):
                state["skipped"] += 1
                continue
            todo.append((f, st.st_size, st.st_mtime))
        state["todo"] = len(todo)

        with ThreadPoolExecutor(max_workers=JOBS) as ex:
            futs = {ex.submit(checker.check, f, deep): (f, s, m) for f, s, m in todo}
            for fut in as_completed(futs):
                if state["cancel"]:
                    for other in futs:
                        other.cancel()
                    break
                f, s, m = futs[fut]
                try:
                    r = fut.result()
                except Exception as e:
                    r = {"status": "BAD", "path": f, "kind": checker.kind_of(f), "duration_s": "", "dims": "",
                         "issues": [f"checker crashed: {e}"]}
                save_result(conn, r, s, m, deep)
                state["done"] += 1
    except Exception as e:
        state["error"] = str(e)
    finally:
        state["finished"] = time.time()
        conn.execute("INSERT OR REPLACE INTO meta VALUES ('last_finished', ?)", (str(state["finished"]),))
        conn.commit()
        conn.close()
        state["running"] = False


def scheduler():
    if SCAN_ON_START:
        start_scan()
    if INTERVAL_H <= 0:
        return
    while True:
        time.sleep(60)
        last = state["finished"] or 0
        if not state["running"] and time.time() - last >= INTERVAL_H * 3600:
            start_scan()


@app.get("/")
def index():
    return send_from_directory(app.static_folder, "index.html")


@app.get("/api/status")
def api_status():
    with db() as c:
        counts = {r["status"]: r["n"] for r in c.execute("SELECT status, COUNT(*) n FROM files GROUP BY status")}
        kinds = {f'{r["kind"]}:{r["status"]}': r["n"]
                 for r in c.execute("SELECT kind, status, COUNT(*) n FROM files GROUP BY kind, status")}
    return jsonify({**state, "counts": counts, "kinds": kinds, "paths": MEDIA_PATHS, "jobs": JOBS,
                    "interval_hours": INTERVAL_H, "pillow": checker.Image is not None})


def query_files(statuses, q, kind):
    sql, args = "SELECT * FROM files WHERE 1=1", []
    if kind in ("video", "image"):
        sql += " AND kind=?"
        args.append(kind)
    if statuses:
        sql += f" AND status IN ({','.join('?' * len(statuses))})"
        args += statuses
    if q:
        sql += " AND (path LIKE ? OR issues LIKE ?)"
        args += [f"%{q}%", f"%{q}%"]
    sql += " ORDER BY CASE status WHEN 'BAD' THEN 0 WHEN 'WARN' THEN 1 ELSE 2 END, path"
    with db() as c:
        return [dict(r) for r in c.execute(sql, args)]


def parse_filter():
    statuses = [s for s in request.args.get("status", "BAD,WARN").upper().split(",") if s in ("OK", "WARN", "BAD")]
    return statuses, request.args.get("q", "").strip(), request.args.get("kind", "")


@app.get("/api/files")
def api_files():
    rows = query_files(*parse_filter())
    limit = int(request.args.get("limit", "2000"))
    return jsonify({"total": len(rows), "rows": rows[:limit]})


@app.get("/api/export.csv")
def api_export():
    rows = query_files(*parse_filter())
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["status", "type", "path", "size_mb", "duration_s", "dimensions", "issues", "checked"])
    for r in rows:
        w.writerow([r["status"], r["kind"], r["path"], f"{(r['size'] or 0) / 1048576:.1f}",
                    "" if r["duration"] is None else f"{r['duration']:.0f}", r["dims"], r["issues"],
                    time.strftime("%Y-%m-%d %H:%M", time.localtime(r["checked_at"]))])
    return Response(buf.getvalue(), mimetype="text/csv",
                    headers={"Content-Disposition": "attachment; filename=media_check_report.csv"})


@app.post("/api/scan")
def api_scan():
    body = request.get_json(silent=True) or {}
    ok = start_scan(full=bool(body.get("full")), deep=bool(body.get("deep")))
    return jsonify({"started": ok}), (200 if ok else 409)


@app.post("/api/cancel")
def api_cancel():
    state["cancel"] = True
    return jsonify({"ok": True})


@app.post("/api/recheck")
def api_recheck():
    body = request.get_json(silent=True) or {}
    path = body.get("path", "")
    if not any(os.path.abspath(path).startswith(os.path.abspath(p) + os.sep) for p in MEDIA_PATHS):
        return jsonify({"error": "path not under MEDIA_PATHS"}), 400
    conn = db()
    try:
        if not os.path.isfile(path):
            conn.execute("DELETE FROM files WHERE path=?", (path,))
            conn.commit()
            return jsonify({"removed": True})
        st = os.stat(path)
        deep = bool(body.get("deep"))
        r = checker.check(path, deep)
        save_result(conn, r, st.st_size, st.st_mtime, deep)
        return jsonify(r)
    finally:
        conn.close()


init_db()
threading.Thread(target=scheduler, daemon=True).start()
