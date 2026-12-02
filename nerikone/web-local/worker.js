// The kernel in the browser: Pyodide (Python) runs kernel.py on smlibwasm (SMLib compiled to WebAssembly).
// The page talks to it with {id, method, path, query, body}; api.py answers like the HTTP server does.
import {loadPyodide} from './vendor/pyodide/pyodide.mjs';
import * as sm from './vendor/smlibwasm/dist/index.js';

let py = null;
const ready = (async () => {
  postMessage({progress: 'Python を読み込み中…', pct: 38});
  py = await loadPyodide({indexURL: new URL('./vendor/pyodide/', import.meta.url).href});
  postMessage({progress: 'numpy を読み込み中…', pct: 62});
  await py.loadPackage('numpy');
  py.registerJsModule('smjs', sm);
  postMessage({progress: 'カーネルを準備中…', pct: 82});
  for (const f of ['smlibpy_shim.py', 'vrml.py', 'meshio.py', 'constraints.py', 'expr.py', 'scad.py', 'kernel.py', 'api.py']) {
    const r = await fetch(new URL('./py/' + f + '?v=__BUILD__', import.meta.url)); py.FS.writeFile(f, new Uint8Array(await r.arrayBuffer()));
  }
  await py.runPythonAsync('import smlibpy_shim\nimport api');
  postMessage({progress: '準備できました', pct: 100});
  postMessage({ready: true});
})().catch(e => postMessage({fatal: String(e && e.message || e)}));

onmessage = async ev => {
  if (ev.data.restore) { // a replacement worker: start from the page's copy of the document
    await ready;
    py.globals.set('_snap', ev.data.restore); py.globals.set('_why', ev.data.why || null);
    py.globals.set('_blobs', py.toPy(Object.fromEntries(Object.entries(ev.data.blobs || {}).map(([h, b]) => [h, new Uint8Array(b)]))));
    try { py.runPython('api.restore(_snap, {h: bytes(b) for h, b in _blobs.items()}, _why)'); postMessage({restored: true}); }
    catch (e) { postMessage({restored: false, error: String(e && e.message || e).slice(0, 300)}); }
    return;
  }
  const {id, method, path, query, body} = ev.data;
  try {
    await ready;
    py.globals.set('_req', py.toPy({method, path, query: query || {}, body: body ? new Uint8Array(body) : new Uint8Array(0)}));
    const out = py.runPython(`
_r = _req.to_py() if hasattr(_req, 'to_py') else _req
_s, _t, _d, _h = api.handle(_r['method'], _r['path'], _r['query'], bytes(_r['body']))
(_s, _t, bytes(_d), _h)`).toJs({dict_converter: Object.fromEntries});
    const [status, ctype, data, headers] = out;
    const buf = data.buffer.slice(data.byteOffset, data.byteOffset + data.byteLength);
    // after a change, a copy of the document goes to the page with the answer (it outlives this worker)
    let snap = null;
    if (method === 'POST' && status === 200) {
      const r = py.runPython('_sv = api.snapshot()\n(_sv[0], {h: memoryview(b) for h, b in _sv[1].items()})').toJs({dict_converter: Object.fromEntries});
      const blobs = Object.fromEntries(Object.entries(r[1]).map(([h, b]) => [h, b.slice().buffer]));
      snap = {text: r[0], blobs};
    }
    postMessage({id, status, ctype, headers, data: buf, snap}, [buf, ...(snap ? Object.values(snap.blobs) : [])]);
  } catch (e) {
    postMessage({id, status: 500, ctype: 'application/json', headers: {}, data: new TextEncoder().encode(JSON.stringify({error: String(e && e.message || e).slice(0, 600)})).buffer});
  }
};
