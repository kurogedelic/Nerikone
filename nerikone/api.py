"""Nerikone's API without a web server: handle(method, path, query, body) -> (status, content_type, bytes, headers).

The browser build (WebAssembly kernel in a Web Worker, see tools/build-web-local.py) calls this directly; it mirrors the
endpoints of server.py for a single local document, without the public-mode limits. Standard library only, plus kernel.py.
"""
import collections
import json
import time

import kernel as K

doc = K.Document()
version = 0
errors: collections.deque = collections.deque(maxlen=200)


def _state(with_scene=True):
    global notice
    d = {"version": version, "doc": doc.summary(), "public": False, "desktop": False}
    if notice:
        d["notice"], notice = notice, None
    if with_scene:
        d["scene"] = K.scene(doc.bodies)
    return d


def _json(obj, code=200):
    return code, "application/json", json.dumps(obj).encode(), {}


def handle(method, path, query=None, body=b""):
    global version
    q = query or {}
    b = None
    try:
        if method == "GET":
            if path == "/api/commands":
                return _json([c.schema() for c in K.COMMANDS.values()])
            if path == "/api/errors":
                return _json(list(errors))
            if path == "/api/version":
                return _json({"version": version})
            if path == "/api/state":
                return _json(_state(q.get("scene", "1") != "0"))
            if path == "/api/inspect":
                name = q.get("body", "")
                if name not in doc.bodies:
                    raise K.BadParams(f"no body '{name}' (have: {sorted(doc.bodies)})")
                return _json(K.inspect_body(doc.bodies[name]))
            if path == "/api/export":
                fmt = q.get("fmt", "step")
                names = [n for n in q.get("bodies", "").split(",") if n]
                try:
                    tol = float(q["tolerance"]) if q.get("tolerance") else None
                except ValueError:
                    raise K.BadParams("tolerance must be a number") from None
                data = K.export(doc, fmt, names, tol)
                return 200, K.EXPORTS.get(fmt, "application/octet-stream"), data, {"Content-Disposition": f'attachment; filename="nerikone.{fmt}"'}
            return _json({"error": "not found"}, 404)
        if path == "/api/import":  # raw file bytes, ?filename=
            name = q.get("filename", "file.step")
            ext = name.rsplit(".", 1)[-1].lower()
            if ext == "nrk":
                doc.load_json(json.loads(body))
            elif ext in ("step", "stp", "stl", "wrl", "wrz", "vrml", "obj", "glb", "3mf", "iges", "igs", "scad"):
                fmt = {"stl": "stl", "wrl": "wrl", "wrz": "wrl", "vrml": "wrl", "obj": "obj", "glb": "glb", "3mf": "3mf", "iges": "iges", "igs": "iges"}.get(ext, "scad" if ext == "scad" else "step")
                stem = "".join(ch for ch in name.rsplit(".", 1)[0] if ch.isalnum() or ch in "_-")[:24] or "Import"
                doc.execute("file.import", {"blob": K.add_blob(bytes(body)), "format": fmt, "name": stem, "to_solid": q.get("to_solid") == "1"})
            else:
                raise K.BadParams("supported: .step .stp .iges .igs .stl .obj .glb .3mf .wrl .wrz .nrk .scad")
            version += 1
            return _json(_state())
        b = json.loads(body or b"{}")
        if path == "/api/exec":
            if b.get("preview"):
                return _json({"scene": K.scene(doc.preview(b["cmd"], b.get("params", {})))})
            before = set(doc.bodies)
            f = doc.execute(b["cmd"], b.get("params", {}))
            version += 1
            return _json({"feature": f, **K.made_and_gone(before, doc.bodies), **_state()})
        if path == "/api/limits":
            lim = doc.limit(b["cmd"], b.get("params", {}), b["param"], float(b["lo"]), float(b["hi"]), b.get("direction"), min(int(b.get("iters", 10)), 12))
            return _json({"max": lim})
        if path == "/api/measure":
            return _json(K.measure(doc, str(b.get("kind", "")), b.get("params", {})))
        if path == "/api/settings":
            doc.set_units(b.get("units"))
            version += 1
            return _json(_state(False))
        if path == "/api/feature":
            if b.get("preview"):
                return _json({"scene": K.scene(doc.preview_update(int(b["id"]), b.get("params", {})))})
            if b.get("delete"):
                doc.delete(int(b["id"]))
            else:
                doc.update(int(b["id"]), b.get("params"), b.get("suppressed"))
            version += 1
            return _json(_state())
        if path in ("/api/undo", "/api/redo"):
            (doc.undo if path.endswith("undo") else doc.redo)()
            version += 1
            return _json(_state())
        if path == "/api/new":
            doc.load_json({"features": []})
            version += 1
            return _json(_state())
        return _json({"error": "not found"}, 404)
    except Exception as e:  # kernel failures are expected while dragging; report, never crash
        msg = str(e) if isinstance(e, K.BadParams) else f"{type(e).__name__}: {e}"
        errors.append({"time": time.strftime("%H:%M:%S"), "path": path, "cmd": (b or {}).get("cmd") if isinstance(b, dict) else None,
                       "preview": bool(isinstance(b, dict) and b.get("preview")), "error": msg})
        return _json({"error": msg}, 400)


# ---- the time limit in the browser: the page keeps a copy of the document after every change, and when the kernel's
# worker has to be replaced (a step ran too long, or WebAssembly failed) the new worker starts from that copy.
_sent_blobs: set = set()
notice = None


def snapshot():
    """(json text of the document and its undo history, {hash: bytes} of imported files not handed over before)."""
    used = doc.blobs_in_history()
    new = {h: K.BLOBS[h] for h in used if h in K.BLOBS and h not in _sent_blobs}
    _sent_blobs.update(new)
    return json.dumps({"version": version, "doc": doc.to_json(with_blobs=False), "history": doc.history()}), new


def restore(text, blobs, why=None):
    """Start from a snapshot() (in a fresh worker); `why` is told to the page once, with the next state."""
    global version, notice
    for h, b in (blobs or {}).items():
        K.BLOBS[str(h)] = bytes(b)
        _sent_blobs.add(str(h))
    saved = json.loads(text)
    doc.load_json(saved["doc"])
    doc.set_history(saved.get("history"))
    version = int(saved.get("version", 0)) + 1
    notice = why
