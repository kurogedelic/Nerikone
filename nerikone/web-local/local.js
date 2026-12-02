// Browser build: api/... requests go to the kernel running in this page's Web Worker (worker.js) instead of a server.
// One request may take TIME_LIMIT seconds. A kernel call cannot be interrupted, so a worker that runs over (or dies) is
// replaced: the new one starts from the copy of the document the page keeps after every change (undo history included).
const TIME_LIMIT = 180;
const pending = new Map(); // id -> {done, what, timer}
let nextId = 1, ready, worker, snap = null, blobs = {}, replacing = null;
let readyP = new Promise(r => { ready = r; });

const box = Object.assign(document.createElement('div'), {id: 'kernelload'});
box.style.cssText = 'position:fixed;inset:0;z-index:99;display:flex;align-items:center;justify-content:center;background:#17181a;color:#e6e8ec;font:12px/1.5 -apple-system,BlinkMacSystemFont,"Hiragino Sans",sans-serif;transition:opacity .4s';
box.innerHTML = '<div style="text-align:center;width:min(280px,70vw)"><div style="font-size:14px;margin-bottom:10px">Nerikone</div>' +
  '<div style="height:4px;border-radius:2px;background:#ffffff1c;overflow:hidden"><div id="kernelbar" style="height:100%;width:8%;border-radius:2px;background:#ffc933;transition:width .6s cubic-bezier(.2,.8,.2,1)"></div></div>' +
  '<div id="kernelmsg" style="color:#8f959e;margin-top:8px">カーネルを読み込み中…</div></div>';
// until the first real step is reported, the bar creeps forward so it never looks stuck (the kernel's own download and compile come first)
let creep = 8; const creeper = setInterval(() => { creep = Math.min(creep + 1.5, 30); const b = document.getElementById('kernelbar'); if (b && parseFloat(b.style.width) < creep) b.style.width = creep + '%'; }, 700);
document.addEventListener('DOMContentLoaded', () => document.body.append(box));
if (document.body) document.body.append(box);

function onMessage(ev) {
  const m = ev.data;
  if (m.restored !== undefined) return;
  if (m.progress && replacing) return;
  if (m.progress) { clearInterval(creeper); const e = document.getElementById('kernelmsg'); if (e) e.textContent = m.progress; const b = document.getElementById('kernelbar'); if (b && m.pct) b.style.width = m.pct + '%'; return; }
  if (m.fatal) { const e = document.getElementById('kernelmsg'); if (e) e.textContent = 'カーネルを読み込めませんでした: ' + m.fatal; return; }
  if (m.ready) { clearInterval(creeper); ready(); box.style.opacity = '0'; setTimeout(() => box.remove(), 500); return; }
  if (m.snap) { snap = m.snap.text; Object.assign(blobs, m.snap.blobs); }
  const p = pending.get(m.id); if (p) { pending.delete(m.id); clearTimeout(p.timer); p.done(m); }
}
function startWorker() {
  worker = new Worker(new URL('./worker.js?v=__BUILD__', import.meta.url), {type: 'module'});
  worker.onmessage = onMessage;
  worker.onerror = () => replace('crash', [...pending.values()].at(0)?.what || '');
}
startWorker();
const errorAnswer = msg => ({status: 400, ctype: 'application/json', headers: {}, data: new TextEncoder().encode(JSON.stringify({error: msg})).buffer});
// Replace the worker; every request still waiting is answered with an error, and the page loads the state again
async function replace(kind, what) {
  if (replacing) return replacing;
  replacing = (async () => {
    worker.terminate();
    const msg = kind === 'timeout' ? `timed out: ${what} ran over ${TIME_LIMIT} s and was stopped; the document is as it was before`
      : `kernel crashed: during ${what}; it was restarted and the document is as it was before`;
    for (const [id, p] of pending) { clearTimeout(p.timer); p.done(errorAnswer(msg)); pending.delete(id); }
    readyP = new Promise(r => { ready = r; });
    let up; const isUp = new Promise(r => { up = r; });
    worker = new Worker(new URL('./worker.js?v=__BUILD__', import.meta.url), {type: 'module'});
    worker.onerror = () => replace('crash', '');
    worker.onmessage = ev => { if (ev.data.ready) up(); else if (ev.data.restored !== undefined) up(ev.data); else onMessage(ev); };
    await isUp;
    if (snap) {
      let back; const restored = new Promise(r => { back = r; });
      worker.onmessage = ev => { if (ev.data.restored !== undefined) back(ev.data); else onMessage(ev); };
      worker.postMessage({restore: snap, blobs, why: null}); // the waiting requests' errors already say what happened
      await restored;
    }
    worker.onmessage = onMessage;
    ready();
  })();
  try { await replacing; } finally { replacing = null; }
}

// offline cache + installable app (see sw.js); only on https or localhost
if ('serviceWorker' in navigator && !location.search.includes('nosw') && (location.protocol === 'https:' || location.hostname === 'localhost')) {
  navigator.serviceWorker.register('sw.js').catch(() => { /* the page works without it */ });
}

const realFetch = window.fetch.bind(window);
window.fetch = async (url, init = {}) => {
  const u = new URL(typeof url === 'string' ? url : url.url, location.href);
  const i = u.pathname.indexOf('/api/');
  if (i < 0) return realFetch(url, init);
  await readyP;
  let body = init.body ?? null;
  if (typeof body === 'string') body = new TextEncoder().encode(body).buffer;
  else if (body instanceof Blob) body = await body.arrayBuffer();
  else if (body && body.buffer) body = body.buffer.slice(body.byteOffset, body.byteOffset + body.byteLength);
  const id = nextId++;
  const query = Object.fromEntries(u.searchParams.entries());
  const method = (init.method || 'GET').toUpperCase(), path = u.pathname.slice(i);
  let what = path.replace('/api/', '');
  if (method === 'POST' && path === '/api/exec' && typeof init.body === 'string') { try { what = JSON.parse(init.body).cmd || what; } catch { /* keep the path */ } }
  const m = await new Promise(res => {
    pending.set(id, {done: res, what, timer: setTimeout(() => replace('timeout', what), TIME_LIMIT * 1000)});
    worker.postMessage({id, method, path, query, body}, body ? [body] : []);
  });
  return new Response(m.data, {status: m.status, headers: {'Content-Type': m.ctype, ...(m.headers || {})}});
};
