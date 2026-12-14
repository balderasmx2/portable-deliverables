"""Local web UI: pick a clip, say what you need to deliver (or tick presets), Plan, Deliver, read the report.

    deliverables ui [--source CLIP] [--port 8767] [--no-open]

Starts the server in the background if it is not running yet (so an agent's command returns at once),
prints {"ok": true, "url": ...} and opens the browser. The server listens on 127.0.0.1 only.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
import uuid
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from . import cli

HOST = "127.0.0.1"
DEFAULT_PORT = 8767
HOME = Path.home()
WORK = cli.ROOT / ".ui"
DEMO = cli.ROOT / "demo"  # clips for Perplexity go here: the chat only sees ~/offline-deliverables
PAGE = Path(__file__).with_name("ui.html")
TYPES = {".html": "text/html; charset=utf-8", ".jpg": "image/jpeg", ".png": "image/png", ".json": "application/json",
         ".csv": "text/csv", ".md5": "text/plain", ".mp4": "video/mp4", ".mov": "video/quicktime"}

PREVIEWS = WORK / "previews"
PREVIEW_LOCK = threading.Lock()
JOBS: dict[str, dict] = {}
FOLDERS: set[Path] = set()  # output folders this server made; only files inside them are served
LOCK = threading.Lock()


def _ns(body: dict, dry: bool) -> argparse.Namespace:
    return argparse.Namespace(sources=[body["source"]], ask=(body.get("ask") or "").strip() or None,
                              preset=body.get("presets") or None, spec=None, hw=bool(body.get("hw")), out=None,
                              name="{stem}_{name}", dry_run=dry, order=None)


def _order(body: dict) -> dict:
    """Save the clip + formats for Perplexity to run, and give the prompt to paste in the chat."""
    ns = _ns(body, True)
    items, meta = cli._specs(ns)
    if not items:
        return {"ok": False, "error": "Nothing picked: describe the deliverables or tick at least one preset."}
    f = cli.save_order([body["source"]], ns.ask, items, ns.hw)
    inside = cli.ROOT in Path(body["source"]).parents
    return {"ok": True, "order": str(f), "labels": [d["label"] for d in items],
            "ignored_words": meta.get("ignored_words", []),
            "prompt": "Use the deliverables skill: deliver the order I picked in the Deliverables UI.",
            "warning": None if inside else (f"This clip is outside {cli.ROOT}. Perplexity only sees that folder: "
                                            f"move the clip into {DEMO} (or upload it here) and pick it again.")}


def _job(jid: str, body: dict) -> None:
    def progress(p):
        with LOCK:
            JOBS[jid]["progress"] = p

    try:
        res = cli.cmd_deliver(_ns(body, False), progress)
        if res.get("ok"):
            with LOCK:
                FOLDERS.add(Path(res["outputs"]["folder"]).resolve())
            res["full"] = json.loads(Path(res["outputs"]["report_json"]).read_text())
        state = {"status": "done", "result": res}
    except Exception as e:  # noqa: BLE001
        state = {"status": "error", "error": f"{type(e).__name__}: {e}"}
    with LOCK:
        JOBS[jid].update(state, finished=time.time())


def preview(src: Path) -> Path:
    """A small H.264 copy any browser can play (ProRes, DNxHR, MXF, VFR webm...). Cached by path, size and time."""
    st = src.stat()
    key = hashlib.sha1(f"{src}|{st.st_size}|{st.st_mtime_ns}".encode()).hexdigest()[:16]
    out = PREVIEWS / f"{key}.mp4"
    with PREVIEW_LOCK:
        if not out.is_file():
            PREVIEWS.mkdir(parents=True, exist_ok=True)
            part = out.with_suffix(".part.mp4")
            subprocess.run(["ffmpeg", "-hide_banner", "-nostdin", "-v", "error", "-y", "-i", str(src), "-map", "0:v:0",
                            "-map", "0:a:0?", "-t", "300", "-vf", "scale=960:-2:flags=bilinear,format=yuv420p",
                            "-c:v", "libx264", "-preset", "veryfast", "-crf", "26", "-c:a", "aac", "-b:a", "128k",
                            "-ac", "2", "-movflags", "+faststart", str(part)], check=True, capture_output=True)
            part.rename(out)
    return out


def _inside_root(f: Path) -> bool:
    return f == cli.ROOT or cli.ROOT in f.parents


class Handler(BaseHTTPRequestHandler):
    server_version = "deliverables-ui"

    def log_message(self, *a):
        pass

    def _send(self, code: int, body: bytes, ctype: str, extra: dict | None = None) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj, code: int = 200) -> None:
        self._send(code, json.dumps(obj, default=str).encode(), "application/json")

    def _local_only(self) -> bool:
        host = (self.headers.get("Host") or "").split(":")[0]
        if host not in ("127.0.0.1", "localhost"):
            self._json({"error": "local only"}, 403)
            return False
        return True

    def _file(self, f: Path) -> None:
        size = f.stat().st_size
        ctype = TYPES.get(f.suffix.lower(), "application/octet-stream")
        rng = self.headers.get("Range")
        if rng and rng.startswith("bytes="):
            a, _, b = rng[6:].partition("-")
            start = int(a or 0)
            end = min(size - 1, int(b) if b else size - 1)
            with f.open("rb") as fh:
                fh.seek(start)
                data = fh.read(end - start + 1)
            return self._send(206, data, ctype, {"Content-Range": f"bytes {start}-{end}/{size}",
                                                 "Accept-Ranges": "bytes"})
        self._send(200, f.read_bytes(), ctype, {"Accept-Ranges": "bytes"})

    def do_GET(self):  # noqa: N802
        if not self._local_only():
            return
        u = urllib.parse.urlparse(self.path)
        q = urllib.parse.parse_qs(u.query)
        if u.path in ("/", "/index.html"):
            return self._send(200, PAGE.read_bytes(), "text/html; charset=utf-8")
        if u.path == "/api/presets":
            return self._json(cli.cmd_presets(None)["presets"])
        if u.path == "/api/ls":
            start = DEMO if DEMO.is_dir() else HOME
            p = Path(q.get("path", [""])[0] or str(start)).expanduser()
            if not p.is_dir():
                p = p.parent if p.parent.is_dir() else HOME
            try:
                items = sorted(p.iterdir(), key=lambda x: (not x.is_dir(), x.name.lower()))
            except PermissionError:
                return self._json({"error": f"cannot read {p}"}, 403)
            return self._json({"path": str(p), "parent": str(p.parent),
                               "dirs": [x.name for x in items if x.is_dir() and not x.name.startswith(".")],
                               "videos": [x.name for x in items if x.is_file() and x.suffix.lower() in cli.VIDEO_EXT]})
        if u.path == "/api/probe":
            src = q.get("source", [""])[0]
            return self._json(cli.cmd_probe(argparse.Namespace(sources=[src])))
        if u.path.startswith("/api/job/"):
            jid = u.path.rsplit("/", 1)[-1]
            with LOCK:
                job = dict(JOBS.get(jid) or {"status": "unknown"})
            if job.get("status") == "running":
                job["elapsed"] = round(time.time() - job["started"], 1)
            return self._json(job)
        if u.path == "/api/ping":
            return self._json({"ok": True})
        if u.path == "/api/preview":
            f = Path(q.get("p", [""])[0]).expanduser().resolve()
            if not f.is_file() or not (_inside_root(f) or f.suffix.lower() in cli.VIDEO_EXT):
                return self._send(404, b"not found", "text/plain")
            try:
                return self._file(preview(f))
            except subprocess.CalledProcessError as e:
                return self._send(500, (e.stderr or b"preview failed")[-500:], "text/plain")
        if u.path == "/file":
            f = Path(q.get("p", [""])[0]).resolve()
            with LOCK:
                ok = any(d == f.parent or d in f.parents for d in FOLDERS)
            if not ok or not f.is_file():
                return self._send(404, b"not found", "text/plain")
            return self._file(f)
        self._send(404, b"not found", "text/plain")

    def do_POST(self):  # noqa: N802
        if not self._local_only():
            return
        u = urllib.parse.urlparse(self.path)
        n = int(self.headers.get("Content-Length") or 0)
        if u.path == "/api/upload":
            name = Path(urllib.parse.parse_qs(u.query).get("name", ["upload.mov"])[0]).name
            if Path(name).suffix.lower() not in cli.VIDEO_EXT:
                return self._json({"error": f"not a video file: {name}"}, 400)
            DEMO.mkdir(parents=True, exist_ok=True)
            dest = DEMO / name
            n_try = 2
            while dest.exists():  # never overwrite a clip already in demo/
                dest = DEMO / f"{Path(name).stem}_{n_try}{Path(name).suffix}"
                n_try += 1
            part = dest.with_name(dest.name + ".uploading")
            with part.open("wb") as f:
                left = n
                while left > 0:
                    chunk = self.rfile.read(min(left, 1 << 22))
                    if not chunk:
                        break
                    f.write(chunk)
                    left -= len(chunk)
            if left > 0:
                part.unlink(missing_ok=True)
                return self._json({"error": "upload interrupted"}, 400)
            part.rename(dest)
            return self._json({"path": str(dest)})
        body = json.loads(self.rfile.read(n) or b"{}")
        if u.path in ("/api/plan", "/api/deliver", "/api/order"):
            src = Path(body.get("source") or "").expanduser()
            if not src.is_file():
                return self._json({"error": f"clip not found: {body.get('source')}"}, 400)
            body["source"] = str(src.resolve())
            if u.path == "/api/plan":
                return self._json(cli.cmd_deliver(_ns(body, True)))
            if u.path == "/api/order":
                return self._json(_order(body))
            jid = time.strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:4]
            with LOCK:
                JOBS[jid] = {"status": "running", "started": time.time(), "progress": None}
            threading.Thread(target=_job, args=(jid, body), daemon=True).start()
            return self._json({"job": jid})
        self._send(404, b"not found", "text/plain")


def serve(port: int) -> None:
    WORK.mkdir(parents=True, exist_ok=True)
    ThreadingHTTPServer((HOST, port), Handler).serve_forever()


def _alive(port: int) -> bool:
    try:
        with urllib.request.urlopen(f"http://{HOST}:{port}/api/ping", timeout=1) as r:
            return r.status == 200
    except Exception:  # noqa: BLE001
        return False


def launch(args) -> dict:
    port = args.port
    if not _alive(port):
        WORK.mkdir(parents=True, exist_ok=True)
        log = WORK / "ui.log"
        subprocess.Popen([sys.executable, "-m", "deliverables.ui", "serve", "--port", str(port)],
                         stdout=log.open("ab"), stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                         start_new_session=True)
        for _ in range(50):
            if _alive(port):
                break
            time.sleep(0.2)
        else:
            return {"ok": False, "command": "ui", "error": f"server did not start, see {log}"}
    url = f"http://{HOST}:{port}/"
    if args.source:
        url += "?" + urllib.parse.urlencode({"source": str(Path(args.source).expanduser().resolve())})
    opened = False
    if not args.no_open:
        opener = shutil.which("xdg-open")
        if opener:
            subprocess.Popen([opener, url], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             start_new_session=True)
            opened = True
        else:
            opened = webbrowser.open(url)
    return {"ok": True, "command": "ui", "url": url, "opened_browser": opened,
            "note": "Local page on this machine only (127.0.0.1). Pick the clip and the formats, press Send to "
                    "Perplexity, then ask Perplexity to deliver the order (or press Deliver to run it here)."}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="deliverables-ui")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("serve")
    s.add_argument("--port", type=int, default=DEFAULT_PORT)
    a = ap.parse_args(argv)
    serve(a.port)
    return 0


if __name__ == "__main__":
    sys.exit(main())
