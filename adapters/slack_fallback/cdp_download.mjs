// cdp_download.mjs — download a Slack file (or any URL) with the logged-in browser session, via the
// Chromium that ma-browser drives (CDP on 127.0.0.1:19825). For files the Slack connector refuses (> 10 MB).
//
//   node cdp_download.mjs <url> <out-dir>     -> prints DOWNLOADED <path> <bytes>  |  exits 1 with a reason
//
// Only this script's own tab is opened and closed; the browser's download behaviour is restored afterwards.
import fs from 'node:fs';
import path from 'node:path';

const [url, outDir] = process.argv.slice(2);
if (!url || !outDir) { console.error('usage: cdp_download.mjs <url> <out-dir>'); process.exit(2); }
fs.mkdirSync(outDir, { recursive: true });
const PORT = process.env.CDP_PORT || '19825';
const TIMEOUT_MS = Number(process.env.CDP_TIMEOUT_MS || 600000);

const ver = await (await fetch(`http://127.0.0.1:${PORT}/json/version`)).json();
const ws = new WebSocket(ver.webSocketDebuggerUrl);
await new Promise((ok, bad) => { ws.onopen = ok; ws.onerror = bad; });
let n = 0;
const pending = new Map();
const listeners = [];
ws.onmessage = (ev) => {
  const m = JSON.parse(ev.data);
  if (m.id && pending.has(m.id)) {
    const { ok, bad } = pending.get(m.id); pending.delete(m.id);
    m.error ? bad(new Error(m.error.message)) : ok(m.result);
  } else if (m.method) listeners.forEach((f) => f(m));
};
const send = (method, params = {}, sessionId) => new Promise((ok, bad) => {
  const id = ++n; pending.set(id, { ok, bad });
  ws.send(JSON.stringify({ id, method, params, ...(sessionId ? { sessionId } : {}) }));
});

const absDir = path.resolve(outDir);
let targetId = null;
let finished = false;
const done = (code, msg) => {
  if (finished) return;
  finished = true;
  (code ? console.error : console.log)(msg);
  cleanup().then(() => process.exit(code));
};
async function cleanup() {
  try { await send('Browser.setDownloadBehavior', { behavior: 'default' }); } catch {}
  if (targetId) { try { await send('Target.closeTarget', { targetId }); } catch {} }
  ws.close();
}

await send('Browser.setDownloadBehavior', { behavior: 'allowAndName', downloadPath: absDir, eventsEnabled: true });
let guid = null;
listeners.push((m) => {
  if (m.method === 'Browser.downloadWillBegin' && !guid) guid = m.params.guid;
  if (m.method === 'Browser.downloadProgress' && m.params.guid === guid) {
    if (m.params.state === 'completed') {
      const p = path.join(absDir, guid);
      done(0, `DOWNLOADED ${p} ${fs.statSync(p).size}`);
    } else if (m.params.state === 'canceled') done(1, 'download canceled');
  }
});
({ targetId } = await send('Target.createTarget', { url, background: true }));

// No download after a while usually means Slack showed a login page instead.
setTimeout(async () => {
  if (guid || finished) return;
  let where = '';
  try {
    const t = (await send('Target.getTargets')).targetInfos.find((x) => x.targetId === targetId);
    where = t ? t.url.replace(/[?#].*/, '') : '';
  } catch {}
  done(1, `no download started (page: ${where || 'unknown'}) — is this browser signed in to Slack?`);
}, 20000);
setTimeout(() => { if (!finished) done(1, 'timed out'); }, TIMEOUT_MS);
