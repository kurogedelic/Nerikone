"""Nerikone HTTP server: the viewer's backend and the API the MCP server drives.

  .venv/bin/python nerikone/server.py                 # local: one shared document  -> http://localhost:8765
  .venv/bin/python nerikone/server.py --public        # web: one document per visitor, with limits
Options: --port N, --host ADDR (default 127.0.0.1), --base /prefix (serve under a sub-path), --debug,
--reload (development: restart when kernel.py / server.py / vrml.py change, keeping the open document),
--time-limit N (seconds one request may take: 180 locally, 60 with --public; 0 turns the guard off).

The time limit needs a second process, because a kernel call cannot be interrupted from inside: this file first runs
as a small supervisor that owns the listening socket and starts the real server as a worker. The worker reports when a
request begins and ends and saves each document after every change; when a request runs over the limit (or the kernel
crashes) the supervisor replaces the worker, which loads the documents as they were before that request.
Standard library only (plus smlibpy through kernel.py).
"""
import collections
import json
import os
import pathlib
import re
import secrets
import shutil
import signal
import socket
import sys
import subprocess
import tempfile
import threading
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

sys.path.insert(0, str(pathlib.Path(__file__).parent))
import kernel as K  # noqa: E402


def _arg(name, default):
    return sys.argv[sys.argv.index(name) + 1] if name in sys.argv else os.environ.get("NERIKONE_" + name[2:].upper(), default)


PUBLIC = "--public" in sys.argv or os.environ.get("NERIKONE_PUBLIC") == "1"
DESKTOP = os.environ.get("NERIKONE_DESKTOP") == "1" and not PUBLIC  # the desktop app: may write into ~/Downloads
BASE = _arg("--base", "").rstrip("/")
WEB = (pathlib.Path(__file__).parent / "web").resolve()
TYPES = {".html": "text/html; charset=utf-8", ".js": "text/javascript", ".css": "text/css", ".woff2": "font/woff2",
         ".woff": "font/woff", ".ttf": "font/ttf", ".svg": "image/svg+xml", ".json": "application/json", ".png": "image/png"}

# Limits (public mode). The kernel runs one operation at a time, so these keep one visitor from starving others.
MAX_UPLOAD = 25 * 1024 * 1024        # bytes per imported file
MAX_JSON = 2 * 1024 * 1024           # bytes per API request
MAX_FEATURES = 400                   # timeline length per document
MAX_SESSIONS = 200                   # documents kept in memory
SESSION_IDLE = 2 * 3600              # seconds before an idle document is dropped
MAX_BLOBS = 400 * 1024 * 1024        # imported files kept in memory, all sessions together

_BUILD = {"stamp": None, "id": "dev"}


def build_id():
    """A short hex number from the contents of the code (viewer and kernel). It is shown in the status bar; it changes with the code."""
    files = sorted(p for p in WEB.glob("*") if p.suffix in (".js", ".css", ".html")) + [pathlib.Path(__file__).parent / n for n in ("kernel.py", "server.py", "api.py", "vrml.py", "meshio.py", "constraints.py", "expr.py", "scad.py")]
    stamp = tuple((str(f), f.stat().st_mtime_ns) for f in files if f.exists())
    if stamp != _BUILD["stamp"]:
        import hashlib
        h = hashlib.sha256()
        for f in files:
            if f.name != "index.html" and f.exists():
                h.update(f.name.encode())
                h.update(f.read_bytes())
        _BUILD.update(stamp=stamp, id=h.hexdigest()[:7])
    return _BUILD["id"]


LOCK = threading.Lock()  # one kernel operation at a time (the kernel is not known to be thread-safe)

# ---- the worker's side of the time limit: tell the supervisor what is running, keep the documents on disk
GUARD = {"dir": None, "fd": None}   # set from --guard-dir / --guard-fd when a supervisor started this process
_NOW = {"s": None, "v": 0}          # the session of the request being served, and its version when the request began
SID_OK = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


TELL = "\x1eNK "  # marks a report line (on Windows the reports share the worker's standard output with its prints)


def _tell(line):
    if GUARD["fd"] is not None:
        try:
            os.write(GUARD["fd"], (TELL + line + "\n").encode())
        except OSError:
            pass


class working:
    """`with working(path):` serves one API request: one at a time, announced to the supervisor, and the document saved
    afterwards if the request changed it."""

    def __init__(self, what):
        self.what = what

    def __enter__(self):
        LOCK.acquire()
        _NOW.update(s=None, v=0)
        _tell("B " + self.what.replace("\n", " ")[:120])

    def __exit__(self, *exc):
        try:
            s = _NOW["s"]
            if s is not None and s.version != _NOW["v"]:
                persist(s)
        finally:
            _tell("E")
            LOCK.release()
        return False


def persist(s):
    """Write a session's document where the next worker finds it (imported files once, by their hash)."""
    d = GUARD["dir"]
    if d is None:
        return
    try:
        doc = s.doc.to_json(with_blobs=False)
        used = s.doc.blobs_in_history()
        for h in used:
            f = d / "blobs" / str(h)
            if SID_OK.match(str(h)) and not f.exists() and h in K.BLOBS:
                f.write_bytes(K.BLOBS[h])
        tmp = d / "sessions" / (s.sid + ".tmp")
        tmp.write_text(json.dumps({"version": s.version, "doc": doc, "blobs": used, "history": s.doc.history()}), encoding="utf-8")
        os.replace(tmp, d / "sessions" / (s.sid + ".json"))
    except Exception as e:  # saving a copy must never fail the request it follows
        print(f"guard: could not save {s.sid}: {e}", flush=True)


def revive(s):
    """Load the document a previous worker saved for this session, if there is one."""
    d = GUARD["dir"]
    f = d / "sessions" / (s.sid + ".json") if d is not None else None
    if f is None or not f.exists():
        return False
    try:
        saved = json.loads(f.read_text(encoding="utf-8"))
        for h in saved.get("blobs", []):
            b = d / "blobs" / str(h)
            if SID_OK.match(str(h)) and h not in K.BLOBS and b.exists():
                K.BLOBS[h] = b.read_bytes()
        s.doc.load_json(saved["doc"])
        s.doc.set_history(saved.get("history"))  # undo goes on working as if nothing happened
        s.version = int(saved.get("version", 0)) + 1  # viewers see a new version and fetch the model again
        return True
    except Exception as e:
        print(f"guard: could not restore {s.sid}: {e}", flush=True)
        return False


def notice_for(s):
    """What the supervisor left for this session (a request it had to stop), once."""
    d = GUARD["dir"]
    f = d / "notices" / s.sid if d is not None else None
    if f is None or not f.exists():
        return None
    try:
        msg = f.read_text(encoding="utf-8")
        f.unlink()
        return msg
    except OSError:
        return None


class Session:
    def __init__(self, sid="shared"):
        self.sid = sid
        self.doc = K.Document()
        self.version = 0
        self.errors: collections.deque = collections.deque(maxlen=200)
        self.seen = time.time()


SESSIONS: dict[str, Session] = {}
SHARED = Session()  # local mode: everyone (the viewer, agents over MCP) edits this one document


def session_for(handler) -> tuple[Session, str | None]:
    """The caller's session, and a cookie to set when a new one was made (public mode only)."""
    if not PUBLIC:
        _NOW.update(s=SHARED, v=SHARED.version)
        _tell("S shared")
        return SHARED, None
    sid = None
    for part in (handler.headers.get("Cookie") or "").split(";"):
        k, _, v = part.strip().partition("=")
        if k == "nk_sid" and v in SESSIONS:
            sid = v
        elif k == "nk_sid" and SID_OK.match(v) and GUARD["dir"] is not None and (GUARD["dir"] / "sessions" / (v + ".json")).exists():
            _tell("S " + v)  # a visitor from before a restart: their document comes back (and loading it is on their clock)
            SESSIONS[v] = Session(v)
            revive(SESSIONS[v])
            sid = v
    now = time.time()
    for k in [k for k, s in SESSIONS.items() if now - s.seen > SESSION_IDLE]:
        forget(k)
    if sid is None:
        if len(SESSIONS) >= MAX_SESSIONS:  # drop the least recently used
            forget(min(SESSIONS, key=lambda k: SESSIONS[k].seen))
        sid = secrets.token_urlsafe(18)
        SESSIONS[sid] = Session(sid)
        cookie = f"nk_sid={sid}; Path={BASE or '/'}; HttpOnly; SameSite=Lax; Max-Age={SESSION_IDLE}"
    else:
        cookie = None
    s = SESSIONS[sid]
    s.seen = now
    _NOW.update(s=s, v=s.version)
    _tell("S " + sid)
    return s, cookie


def forget(sid):
    SESSIONS.pop(sid, None)
    if GUARD["dir"] is not None and SID_OK.match(sid):
        for f in (GUARD["dir"] / "sessions" / (sid + ".json"), GUARD["dir"] / "notices" / sid):
            f.unlink(missing_ok=True)


def trim_blobs():
    """Keep imported files under MAX_BLOBS, dropping ones no live document uses."""
    total = sum(len(b) for b in K.BLOBS.values())
    if total <= MAX_BLOBS:
        return
    live = {f["params"].get("blob") for s in [SHARED, *SESSIONS.values()] for f in s.doc.features if f["cmd"] == "file.import"}
    for h in list(K.BLOBS):
        if total <= MAX_BLOBS:
            break
        if h not in live:
            total -= len(K.BLOBS.pop(h))


def log_error(s: Session, path, body, msg):
    entry = {"time": time.strftime("%H:%M:%S"), "path": path, "cmd": (body or {}).get("cmd") or (body or {}).get("id"),
             "preview": bool((body or {}).get("preview")), "error": msg}
    last = s.errors[-1] if s.errors else None
    if last and last["error"] == msg and last["cmd"] == entry["cmd"]:
        last["count"] = last.get("count", 1) + 1
        last["time"] = entry["time"]
    else:
        s.errors.append(entry)


def state(s: Session, with_scene=True):
    d = {"version": s.version, "doc": s.doc.summary(), "public": PUBLIC, "desktop": DESKTOP}
    note = notice_for(s)
    if note:
        d["notice"] = note
    if with_scene:
        d["scene"] = K.scene(s.doc.bodies)
    return d


def save_download(name, data):
    safe = "".join(ch for ch in os.path.basename(name) if ch.isalnum() or ch in "._- ").strip(". ") or "nerikone.bin"
    folder = pathlib.Path.home() / "Downloads"
    folder.mkdir(exist_ok=True)
    stem, dot, ext = safe.rpartition(".")
    stem, ext = (stem, "." + ext) if dot else (safe, "")
    target, n = folder / safe, 1
    while target.exists():
        n += 1
        target = folder / f"{stem} ({n}){ext}"
    target.write_bytes(data)
    return {"name": target.name, "path": str(target)}


class TooLarge(Exception):
    pass


class H(BaseHTTPRequestHandler):
    cookie = None

    def _send(self, code, data: bytes, ctype="application/json", extra=None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        if self.cookie:
            self.send_header("Set-Cookie", self.cookie)
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def _json(self, obj, code=200):
        self._send(code, json.dumps(obj).encode())

    def _body(self, limit):
        n = int(self.headers.get("Content-Length", 0) or 0)
        if PUBLIC and n > limit:
            raise TooLarge(f"too large ({n // 1024} KB; the limit is {limit // (1024 * 1024)} MB)")
        return self.rfile.read(n)

    def _path(self):
        u = urlparse(self.path)
        path = u.path
        if BASE and (path == BASE or path.startswith(BASE + "/")):
            path = path[len(BASE):] or "/"
        return path, {k: v[0] for k, v in parse_qs(u.query).items()}

    def do_GET(self):
        path, q = self._path()
        if path == "/health":  # readiness probe for container hosts
            return self._send(200, b"ok", "text/plain")
        if path.startswith("/api/"):
            try:
                with working("GET " + path):
                    s, self.cookie = session_for(self)
                    doc = s.doc
                    if path == "/api/commands":
                        return self._json([c.schema() for c in K.COMMANDS.values()])
                    if path == "/api/errors":
                        return self._json(list(s.errors))
                    if path == "/api/version":
                        return self._json({"version": s.version})
                    if path == "/api/state":
                        return self._json(state(s, q.get("scene", "1") != "0"))
                    if path == "/api/inspect":
                        name = q.get("body", "")
                        if name not in doc.bodies:
                            raise K.BadParams(f"no body '{name}' (have: {sorted(doc.bodies)})")
                        return self._json(K.inspect_body(doc.bodies[name]))
                    if path == "/api/export":
                        fmt = q.get("fmt", "step")
                        names = [n for n in q.get("bodies", "").split(",") if n]
                        try:
                            tol = float(q["tolerance"]) if q.get("tolerance") else None
                        except ValueError:
                            raise K.BadParams("tolerance must be a number") from None
                        data = K.export(doc, fmt, names, tol)
                        return self._send(200, data, K.EXPORTS.get(fmt, "application/octet-stream"),
                                          {"Content-Disposition": f'attachment; filename="nerikone.{fmt}"'})
            except Exception as e:
                return self._json({"error": str(e)}, 400)
            return self._json({"error": "not found"}, 404)
        p = (WEB / ("index.html" if path in ("/", "") else path.lstrip("/"))).resolve()
        if not p.is_relative_to(WEB) or not p.is_file():
            return self._json({"error": "not found"}, 404)
        data = p.read_bytes()
        if p.name == "index.html" and p.parent == WEB:  # the page shows the build number
            data = data.replace(b'name="nerikone-build" content="dev"', f'name="nerikone-build" content="{build_id()}"'.encode())
        self._send(200, data, TYPES.get(p.suffix, "application/octet-stream"),
                   {"Cache-Control": "no-cache"})

    def do_POST(self):
        path, q = self._path()
        body, s = None, SHARED
        try:
            with working("POST " + path):
                s, self.cookie = session_for(self)
                doc = s.doc
                full = PUBLIC and len(doc.features) >= MAX_FEATURES
                cap = f"this document reached {MAX_FEATURES} steps; save it (.nrk) and start a new one"
                if full and path == "/api/import":
                    raise K.BadParams(cap)
                if path == "/api/save-download" and DESKTOP:  # raw bytes -> ~/Downloads/<name> (desktop app only)
                    return self._json(save_download(q.get("filename", "nerikone.bin"), self._body(1 << 31)))
                if path == "/api/import":  # raw file bytes, ?filename=
                    data, name = self._body(MAX_UPLOAD), q.get("filename", "file.step")
                    ext = name.rsplit(".", 1)[-1].lower()
                    if ext == "nrk":
                        doc.load_json(json.loads(data))
                    elif ext in ("step", "stp", "stl", "wrl", "wrz", "vrml", "obj", "glb", "3mf", "iges", "igs", "scad"):
                        fmt = {"stl": "stl", "wrl": "wrl", "wrz": "wrl", "vrml": "wrl", "obj": "obj", "glb": "glb", "3mf": "3mf", "iges": "iges", "igs": "iges"}.get(ext, "scad" if ext == "scad" else "step")
                        stem = "".join(ch for ch in name.rsplit(".", 1)[0] if ch.isalnum() or ch in "_-")[:24] or "Import"
                        doc.execute("file.import", {"blob": K.add_blob(data), "format": fmt, "name": stem,
                                                    "to_solid": q.get("to_solid") == "1"})
                        trim_blobs()
                    else:
                        raise K.BadParams("supported: .step .stp .iges .igs .stl .obj .glb .3mf .wrl .wrz .nrk .scad")
                    s.version += 1
                    return self._json(state(s))
                body = json.loads(self._body(MAX_JSON) or b"{}")
                if path == "/api/exec":
                    if full and not body.get("preview"):
                        raise K.BadParams(cap)
                    if body.get("preview"):
                        return self._json({"scene": K.scene(doc.preview(body["cmd"], body.get("params", {})))})
                    before = set(doc.bodies)
                    _tell("C " + str(body.get("cmd"))[:60])
                    f = doc.execute(body["cmd"], body.get("params", {}))
                    s.version += 1
                    return self._json({"feature": f, **K.made_and_gone(before, doc.bodies), **state(s)})
                if path == "/api/limits":  # {cmd, params, param, lo, hi, direction?, iters?}
                    lim = doc.limit(body["cmd"], body.get("params", {}), body["param"], float(body["lo"]), float(body["hi"]),
                                    body.get("direction"), min(int(body.get("iters", 10)), 12))
                    return self._json({"max": lim})
                if path == "/api/measure":  # {kind, params}: exact measurements, nothing changes
                    return self._json(K.measure(doc, str(body.get("kind", "")), body.get("params", {})))
                if path == "/api/settings":  # {units}
                    doc.set_units(body.get("units"))
                    s.version += 1
                    return self._json(state(s, False))
                if path == "/api/feature":
                    if body.get("preview"):
                        return self._json({"scene": K.scene(doc.preview_update(int(body["id"]), body.get("params", {})))})
                    if body.get("delete"):
                        doc.delete(int(body["id"]))
                    else:
                        doc.update(int(body["id"]), body.get("params"), body.get("suppressed"))
                    s.version += 1
                    return self._json(state(s))
                if path in ("/api/undo", "/api/redo"):
                    (doc.undo if path.endswith("undo") else doc.redo)()
                    s.version += 1
                    return self._json(state(s))
                if path == "/api/new":
                    doc.load_json({"features": []})
                    s.version += 1
                    return self._json(state(s))
            self._json({"error": "not found"}, 404)
        except Exception as e:  # kernel failures are expected while dragging; report, never crash
            msg = str(e) if isinstance(e, (K.BadParams, TooLarge)) else f"{type(e).__name__}: {e}"
            if "--debug" in sys.argv and not isinstance(e, K.BadParams):
                traceback.print_exc()
            log_error(s, path if not q.get("filename") else f"{path} {q['filename']}", body if isinstance(body, dict) else None, msg)
            self._json({"error": msg}, 413 if isinstance(e, TooLarge) else 400)

    def log_message(self, *a):
        pass


def watch_and_reload():
    """--reload: when the Python files change, save the shared document, restart this process, and load it back.
    The viewer files (web/) need no restart: reload the page."""
    here = pathlib.Path(__file__).parent
    files = [here / n for n in ("kernel.py", "server.py", "vrml.py", "meshio.py", "constraints.py", "expr.py", "scad.py", "api.py")]
    def stamp():
        try:
            return [f.stat().st_mtime if f.exists() else 0 for f in files]
        except OSError:  # the disk went away for a moment (an external drive): keep watching
            return None
    seen = stamp()
    while True:
        time.sleep(1)
        now = stamp()
        if now is None or now == seen:
            continue
        if seen is None:  # first look after the disk came back: this is the state to compare with
            seen = now
            continue
        time.sleep(0.3)  # let the editor finish writing
        try:
            compile((here / "kernel.py").read_text(encoding="utf-8"), "kernel.py", "exec")
            compile((here / "server.py").read_text(encoding="utf-8"), "server.py", "exec")
        except SyntaxError as e:
            print(f"reload: not restarting, syntax error: {e}", flush=True)
            seen = now
            continue
        # a file caught half-way through an edit can parse and still fail on import: try it in a separate process first
        chk = subprocess.run([sys.executable, "-c", "import kernel, server"], cwd=here, capture_output=True, text=True)
        if chk.returncode != 0:
            print("reload: not restarting, the new code does not import:\n" + chk.stderr.strip().splitlines()[-1], flush=True)
            seen = now
            continue
        keep = pathlib.Path(tempfile.gettempdir()) / f"nerikone-reload-{os.getpid()}.nrk"
        with LOCK:
            keep.write_text(json.dumps(SHARED.doc.to_json()), encoding="utf-8")
        print("reload: restarting with the new code", flush=True)
        args = [a for a in sys.argv if not a.startswith("--restore=")] + [f"--restore={keep}"]
        os.execv(sys.executable, [sys.executable, *args])


def supervise(limit):
    """Own the listening socket, run the server as a worker, and replace the worker when a request overruns `limit`
    seconds or the worker dies. Requests that arrive meanwhile wait on the socket.
    POSIX: the worker inherits the socket and a pipe for its reports. Windows (no inherited descriptors): the socket goes
    over with socket.share, and the reports come on the worker's standard output, marked, among its prints."""
    port, host = int(_arg("--port", "8765")), _arg("--host", "127.0.0.1")
    sock = socket.socket(socket.AF_INET6 if ":" in host else socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind((host, port))
    sock.listen(128)
    win = os.name == "nt"
    if not win:
        sock.set_inheritable(True)
    d = pathlib.Path(tempfile.mkdtemp(prefix="nerikone-guard-"))
    for sub in ("sessions", "blobs", "notices"):
        (d / sub).mkdir()
    state = {"proc": None, "stop": False}

    def stop(*_):
        state["stop"] = True
        if state["proc"] is not None and state["proc"].poll() is None:
            state["proc"].terminate()
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    starts = collections.deque(maxlen=6)
    try:
        while not state["stop"]:
            starts.append(time.time())
            if len(starts) == 6 and starts[-1] - starts[0] < 20:
                print("guard: the server keeps failing to start; giving up", flush=True)
                return 1
            args = [a for a in sys.argv[1:] if not a.startswith(("--guard-", "--listen-"))]
            cmd = [sys.executable, os.path.abspath(__file__), *args, "--worker", f"--guard-dir={d}"]
            if win:
                proc = subprocess.Popen(cmd + ["--guard-fd=1", "--listen-share"], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
                data = sock.share(proc.pid)
                proc.stdin.write(len(data).to_bytes(4, "big") + data)
                proc.stdin.flush()  # left open: the worker reads it to the end, which comes when this process is gone
                reports = proc.stdout
            else:
                r, w = os.pipe()
                os.set_inheritable(w, True)
                proc = subprocess.Popen(cmd + [f"--guard-fd={w}", f"--listen-fd={sock.fileno()}"], pass_fds=[w, sock.fileno()])
                os.close(w)
                reports = os.fdopen(r, "rb")
            state["proc"] = proc
            lines = collections.deque()  # filled by a thread: a pipe cannot be waited on with a time-out on every system

            def read(f=reports):
                for raw in iter(f.readline, b""):
                    lines.append(raw.decode("utf-8", "replace").rstrip("\r\n"))
            reader = threading.Thread(target=read, daemon=True)
            reader.start()
            busy, sid, what, why = None, None, "", None
            while True:
                alive = proc.poll() is None
                while lines:
                    line = lines.popleft()
                    if not line.startswith(TELL):
                        print(line, flush=True)  # the worker's own output (Windows)
                        continue
                    line = line[len(TELL):]
                    if line.startswith("B "):
                        busy, sid, what = time.time(), None, line[2:]
                    elif line.startswith("S "):
                        sid = line[2:]
                    elif line.startswith("C "):
                        what = line[2:]
                    elif line == "E":
                        busy = None
                if not alive:
                    break
                if busy is not None and limit and time.time() - busy > limit and not state["stop"]:
                    why = f"timeout: {what}"
                    print(f"guard: a request ran over {limit:g} s ({what}); restarting the server", flush=True)
                    proc.kill()
                    proc.wait()
                    break
                time.sleep(0.2)
            reader.join(2)
            reports.close()
            if state["stop"] or (proc.returncode == 0 and why is None):
                return 0
            if why is None:
                why = f"crash: {what}" if busy is not None else None
                print(f"guard: the server stopped (exit {proc.returncode}); starting it again", flush=True)
            if why and sid and SID_OK.match(sid):
                (d / "notices" / sid).write_text(why, encoding="utf-8")
        return 0
    finally:
        shutil.rmtree(d, ignore_errors=True)
        sock.close()


def _leave_with_parent():
    """A worker whose supervisor is gone has nobody to serve: leave. POSIX: the worker is handed to another parent.
    Windows keeps the old parent's id, so there the supervisor's end of standard input closing is the sign."""
    if "--listen-share" in sys.argv:
        try:
            while sys.stdin.buffer.read(4096):
                pass
        except (OSError, ValueError):
            pass
        os._exit(0)
    parent = os.getppid()
    while True:
        time.sleep(2)
        if os.getppid() != parent:
            os._exit(0)


if __name__ == "__main__":
    LIMIT = float(_arg("--time-limit", "60" if PUBLIC else "180"))
    if LIMIT > 0 and "--worker" not in sys.argv and "--no-guard" not in sys.argv:
        try:
            code = supervise(LIMIT)
        except Exception as e:  # the guard must never cost the server: without it, it runs as it always did
            print(f"guard: could not start ({type(e).__name__}: {e}); running without the time limit", flush=True)
            code = None
        if code == 0:
            sys.exit(0)
        if code == 1:
            print("guard: running without the time limit", flush=True)
    restored = any(a.startswith("--restore=") for a in sys.argv)
    for a in sys.argv:
        if a.startswith("--guard-dir="):
            GUARD["dir"] = pathlib.Path(a.split("=", 1)[1])
        if a.startswith("--guard-fd="):
            GUARD["fd"] = int(a.split("=", 1)[1])
    if GUARD["dir"] is not None and "--listen-share" not in sys.argv:
        threading.Thread(target=_leave_with_parent, daemon=True).start()
        if not PUBLIC and not restored and revive(SHARED):
            print(f"guard: document restored ({len(SHARED.doc.features)} steps)", flush=True)
    for a in sys.argv:
        if a.startswith("--restore="):  # coming back from a --reload restart
            keep = pathlib.Path(a.split("=", 1)[1])
            try:
                SHARED.doc.load_json(json.loads(keep.read_text(encoding="utf-8")))
                SHARED.doc.undo_stack.clear()
                SHARED.version = int(time.time())  # viewers see a new version and fetch the model again
                print(f"reload: document restored ({len(SHARED.doc.features)} steps)", flush=True)
            except Exception as e:  # never lose the server over a restore
                print(f"reload: could not restore the document: {e}", flush=True)
            keep.unlink(missing_ok=True)
    if "--reload" in sys.argv and not PUBLIC:
        threading.Thread(target=watch_and_reload, daemon=True).start()
    port = int(_arg("--port", "8765"))
    host = _arg("--host", "127.0.0.1")
    print(f"Nerikone{' (public)' if PUBLIC else ''}: http://{host}:{port}{BASE or ''}/")
    ThreadingHTTPServer.allow_reuse_address = True
    listen = next((int(a.split("=", 1)[1]) for a in sys.argv if a.startswith("--listen-fd=")), None)
    if "--listen-share" in sys.argv:  # Windows: the supervisor's socket, sent over standard input
        n = int.from_bytes(sys.stdin.buffer.read(4), "big")
        shared = socket.fromshare(sys.stdin.buffer.read(n))
        threading.Thread(target=_leave_with_parent, daemon=True).start()  # now standard input only says the supervisor lives
        srv = ThreadingHTTPServer((host, port), H, bind_and_activate=False)
        srv.socket.close()
        srv.socket = shared
        srv.server_address = srv.socket.getsockname()[:2]
        srv.serve_forever()
    elif listen is None:
        ThreadingHTTPServer((host, port), H).serve_forever()
    else:  # the supervisor's socket: connections made while a worker is being replaced wait on it
        srv = ThreadingHTTPServer((host, port), H, bind_and_activate=False)
        srv.socket.close()
        srv.socket = socket.socket(fileno=listen)
        srv.server_address = srv.socket.getsockname()[:2]
        srv.serve_forever()
