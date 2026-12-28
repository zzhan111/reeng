// reeng-inbox: an always-on inbox for recordings from any device. WIN fetches from it whenever it is on.
//
// Devices (key UPLOAD_KEY as ?k=, Bearer, or the cookie the status page sets):
//   PUT  /up           body = the file; headers X-Name, X-Hint (start time), X-Device (all optional, URL-encoded)
//   GET  /             status page: every recording, its state, a start-time box, an upload box
//   GET  /setup        how to make the iPhone Share-menu shortcut (shows the upload address)
//   POST /hint/:id     start time from the status page;  POST /retry/:id
// WIN (Bearer WIN_KEY):
//   GET  /api/queue    work: [{id, op: ingest|retime, name, received, size, device, hint, ct}]
//   GET  /api/file/:id the original
//   POST /api/done/:id {state: fused|failed, op, hint, summary: {start, end, lines, source, unc, offset}, error}
//
// R2 layout: inbox/<id> original, until WIN has it · meta/<id> state (custom metadata) · q/<id> work for WIN
//            sys/win when WIN last asked for work.

const MAX_BYTES = 100 * 1024 * 1024;           // Workers free plan request body limit
const ID_RE = /^\d{8}T\d{6}-[a-z0-9]{6}$/;
const enc = new TextEncoder();

export default {
  async fetch(req, env) {
    const url = new URL(req.url);
    const p = url.pathname;
    try {
      if (p.startsWith('/api/')) {
        if (!(await same(bearer(req), env.WIN_KEY))) return text('forbidden', 403);
        return await winApi(req, env, p);
      }
      const qk = url.searchParams.get('k');
      const key = bearer(req) || qk || cookie(req, 'k');
      if (!(await same(key, env.UPLOAD_KEY))) {
        return req.method === 'GET' ? page('录音收件箱', '<p>请用设置链接打开一次这个页面。</p>', 401) : text('forbidden', 403);
      }
      if (req.method === 'PUT' && p === '/up') return await upload(req, env);
      if (req.method === 'GET' && qk && (p === '/' || p === '/setup')) {
        // remember this browser, then take the key out of the address bar
        return new Response(null, { status: 303, headers: {
          location: p, 'set-cookie': `k=${qk}; Path=/; Max-Age=31536000; HttpOnly; Secure; SameSite=Lax` } });
      }
      if (req.method === 'GET' && p === '/') return await statusPage(env);
      if (req.method === 'GET' && p === '/setup') return setupPage(url, key);
      if (req.method === 'POST' && p.startsWith('/hint/')) return await setHint(req, env, p.slice(6));
      if (req.method === 'POST' && p.startsWith('/retry/')) return await retry(env, p.slice(7));
      return text('not found', 404);
    } catch (e) {
      return text('error: ' + (e && e.message || e), 500);
    }
  },
};

// ------------------------------------------------------------------ devices

async function upload(req, env) {
  const len = Number(req.headers.get('content-length') || 0);
  if (!len) return text('没有收到文件', 411);
  if (len > MAX_BYTES) return text('文件超过 100 MB，暂不支持', 413);
  const now = Date.now();
  const name = (dec(req.headers.get('x-name')) || 'recording').replace(/[\r\n\t]/g, ' ').slice(0, 160);
  const device = clean(dec(req.headers.get('x-device')) || 'iphone');
  const hint = (dec(req.headers.get('x-hint')) || '').slice(0, 80);
  const ct = (req.headers.get('content-type') || '').split(';')[0].trim().slice(0, 60) || 'application/octet-stream';
  const id = stamp(now) + '-' + rand(6);
  const obj = await env.BUCKET.put('inbox/' + id, req.body, { httpMetadata: { contentType: ct } });
  const m = { name, received: String(now), size: String(obj.size), device, hint, ct };
  await env.BUCKET.put('meta/' + id, '', { customMetadata: { ...m, state: 'waiting' } });
  await env.BUCKET.put('q/' + id, '', { customMetadata: { ...m, op: 'ingest' } });
  return text(`已入库 · ${name} · ${(obj.size / 1048576).toFixed(1)} MB\nWIN 开机后自动转写、融合`);
}

async function setHint(req, env, id) {
  if (!ID_RE.test(id)) return text('bad id', 400);
  const start = String((await req.formData()).get('start') || '').trim().slice(0, 80);
  const meta = await env.BUCKET.head('meta/' + id);
  if (!meta) return text('not found', 404);
  if (!start) return redirect('/');
  const m = { ...meta.customMetadata, hint: start };
  const q = await env.BUCKET.head('q/' + id);
  if (m.state === 'waiting' || m.state === 'failed') {
    const base = q ? q.customMetadata : pick(m);
    await env.BUCKET.put('q/' + id, '', { customMetadata: { ...base, op: 'ingest', hint: start } });
    m.state = 'waiting';
  } else {
    await env.BUCKET.put('q/' + id, '', { customMetadata: { ...pick(m), op: 'retime', hint: start } });
    m.state = 'retiming';
  }
  await env.BUCKET.put('meta/' + id, '', { customMetadata: m });
  return redirect('/');
}

async function retry(env, id) {
  if (!ID_RE.test(id)) return text('bad id', 400);
  const meta = await env.BUCKET.head('meta/' + id);
  if (!meta || !(await env.BUCKET.head('inbox/' + id))) return text('原文件已不在收件箱', 404);
  const m = { ...meta.customMetadata, state: 'waiting', error: '' };
  await env.BUCKET.put('q/' + id, '', { customMetadata: { ...pick(m), op: 'ingest' } });
  await env.BUCKET.put('meta/' + id, '', { customMetadata: m });
  return redirect('/');
}

// ------------------------------------------------------------------ WIN

async function winApi(req, env, p) {
  if (req.method === 'GET' && p === '/api/queue') {
    const q = await listAll(env, 'q/');
    await env.BUCKET.put('sys/win', '', { customMetadata: { seen: String(Date.now()) } });
    return json(q.map((o) => ({ id: o.key.slice(2), ...o.customMetadata })));
  }
  const m = p.match(/^\/api\/(file|done)\/([^/]+)$/);
  if (!m || !ID_RE.test(m[2])) return text('not found', 404);
  const id = m[2];
  if (m[1] === 'file' && req.method === 'GET') {
    const o = await env.BUCKET.get('inbox/' + id);
    if (!o) return text('gone', 404);
    return new Response(o.body, { headers: {
      'content-type': (o.httpMetadata && o.httpMetadata.contentType) || 'application/octet-stream',
      'content-length': String(o.size) } });
  }
  if (m[1] === 'done' && req.method === 'POST') {
    const r = await req.json();
    const meta = await env.BUCKET.head('meta/' + id);
    // when a new start time fails, the recording stays fused at its old one (its original is gone: no retry)
    const s = { ...(meta ? meta.customMetadata : {}), state: r.state === 'fused' || r.op === 'retime' ? 'fused' : 'failed',
                error: String(r.error || '').slice(0, 300), done: String(Date.now()) };
    for (const k of ['start', 'end', 'lines', 'source', 'unc', 'offset']) {
      const v = r.summary && r.summary[k];
      if (v !== undefined && v !== null) s[k] = String(v).slice(0, 60); else if (r.state === 'fused') delete s[k];
    }
    // a start time typed while WIN was working must survive this report
    const q = await env.BUCKET.head('q/' + id);
    if (q) {
      const c = q.customMetadata;
      if ((c.op || '') === (r.op || '') && (c.hint || '') === (r.hint || '')) await env.BUCKET.delete('q/' + id);
      else if (s.state === 'fused') {
        await env.BUCKET.put('q/' + id, '', { customMetadata: { ...c, op: 'retime' } });
        s.state = 'retiming';
        s.hint = c.hint || s.hint;
      }
    }
    await env.BUCKET.put('meta/' + id, '', { customMetadata: s });
    if (r.state === 'fused') await env.BUCKET.delete('inbox/' + id);   // WIN keeps the original now
    return json({ ok: true, state: s.state });
  }
  return text('not found', 404);
}

// ------------------------------------------------------------------ pages

const SOURCE = {
  'audio_match:win_mic': '与 WIN 麦克风的声音对齐',
  user_hint: '按你给的开始时间',
  export_time_minus_duration: '估计（分享时间 − 时长）',
  upload_minus_duration: '估计（上传时间 − 时长）',
};

async function statusPage(env) {
  const items = (await listAll(env, 'meta/')).reverse();
  const win = await env.BUCKET.head('sys/win');
  const rows = items.map((o) => row(o.key.slice(5), o.customMetadata)).join('');
  const body = `
<p class="muted">WIN 上次来取：${win ? `<time data-ms="${esc(win.customMetadata.seen)}"></time>` : '还没有'}
 · 共 ${items.length} 条 · <a href="/setup">iPhone 快捷指令设置</a></p>
<form id="up"><input type="file" id="f" multiple accept="audio/*,video/*,.m4a,.mp3,.wav,.aac,.caf">
<button>上传</button> <span id="upmsg" class="muted"></span></form>
<ul>${rows || '<li class="muted">还没有录音</li>'}</ul>
<script>
document.getElementById('up').onsubmit = async (e) => {
  e.preventDefault();
  const msg = document.getElementById('upmsg');
  for (const f of document.getElementById('f').files) {
    msg.textContent = '上传中 ' + f.name + ' …';
    const r = await fetch('/up', { method: 'PUT', body: f, headers: {
      'x-name': encodeURIComponent(f.name.replace(/\\.[^.]+$/, '')), 'x-device': 'web',
      'content-type': f.type || 'application/octet-stream' } });
    msg.textContent = r.ok ? '已入库 ' + f.name : '失败：' + (await r.text());
    if (!r.ok) return;
  }
  location.reload();
};
for (const f of document.querySelectorAll('form.hint')) f.onsubmit = (e) => {
  const v = f.querySelector('input[type=datetime-local]').value;
  if (!v) { e.preventDefault(); return; }
  f.querySelector('input[name=start]').value = '@' + new Date(v).getTime();   // this device's own time zone
};
</script>`;
  return page('录音收件箱', body);
}

function row(id, m) {
  const name = esc(m.name || id);
  const size = (Number(m.size || 0) / 1048576).toFixed(1) + ' MB';
  const recv = `<time data-ms="${esc(m.received)}"></time>`;
  let state;
  if (m.state === 'fused') {
    const est = m.source === 'export_time_minus_duration' || m.source === 'upload_minus_duration';
    state = `<time data-ms="${esc(m.start)}"></time>–<time data-ms="${esc(m.end)}" data-t></time> · ${esc(m.lines)} 句`
      + `<br><span class="${est ? 'warn' : 'muted'}">${est ? '⚠️ ' : ''}时间：${esc(SOURCE[m.source] || m.source || '')}`
      + `${m.unc ? ` ±${(Number(m.unc) / 1000).toFixed(m.unc < 1000 ? 2 : 0)}s` : ''}</span>`
      + (m.error ? `<br><span class="warn">改时间失败：${esc(m.error)}</span>` : '')
      + hintForm(id, est ? '填开始时间' : '改开始时间', !est);
  } else if (m.state === 'retiming') {
    state = `改时间中，等 WIN 来取（${hintText(m.hint)}）`;
  } else if (m.state === 'failed') {
    state = `<span class="warn">失败：${esc(m.error || '')}</span>`
      + `<form method="post" action="/retry/${esc(id)}" class="inline"><button>重试</button></form>`;
  } else {
    state = '等 WIN 来取' + (m.hint ? `（开始 ${hintText(m.hint)}）` : '') + hintForm(id, '填开始时间', true);
  }
  return `<li><b>${name}</b> <span class="muted">${size} · 收到 ${recv}</span><div>${state}</div></li>`;
}

function hintText(h) {
  return /^@\d+$/.test(h || '') ? `<time data-ms="${h.slice(1)}"></time>` : esc(h || '');
}

function hintForm(id, label, folded) {
  const f = `<form method="post" action="/hint/${esc(id)}" class="hint"><input type="datetime-local" required>`
    + `<input type="hidden" name="start"><button>${label}</button></form>`;
  return folded ? `<details><summary>${label}</summary>${f}</details>` : f;
}

function setupPage(url, key) {
  const up = `${url.origin}/up?k=${key}`;
  const body = `
<p>这台设备已登录收件箱：以后直接打开 <a href="/">${esc(url.origin)}</a> 看状态。</p>
<p>上传地址（只粘贴到快捷指令里，不要外传）：</p>
<p><input id="u" value="${esc(up)}" readonly style="width:100%"> <button onclick="navigator.clipboard.writeText(document.getElementById('u').value).then(()=>this.textContent='已复制')">复制</button></p>
<h3>iPhone：在共享菜单里加「存到录音收件箱」</h3>
<ol>
<li>打开「快捷指令」App → 右上角 <b>+</b> → 顶部名字改成「存到录音收件箱」。</li>
<li>点底部 <b>ⓘ</b> → 打开「在共享表单中显示」；共享表单类型只留「文件」。</li>
<li>添加操作「<b>获取文件的详细信息</b>」→ 详细信息选「名称」，文件选「快捷指令输入」。</li>
<li>添加操作「<b>URL 编码</b>」→ 编码上一步的「名称」。</li>
<li>添加操作「<b>获取 URL 的内容</b>」→ URL 粘贴上面的上传地址；展开后：方法 <b>PUT</b>；
  头部加一项 <code>X-Name</code> = 上一步的「URL 编码文本」；请求体选「文件」= 「快捷指令输入」。</li>
<li>添加操作「<b>显示通知</b>」→ 内容选「URL 的内容」。完成。</li>
</ol>
<p>用法：语音备忘录 → 某条录音 → <b>…</b> → 共享 → 「存到录音收件箱」。第一次会问是否允许连接，选允许。几秒后通知「已入库」。</p>
<p class="muted">分享出来的文件只带分享时间，不带录音开始时间。录完马上分享最准；补发旧录音时，在状态页填开始时间。</p>
<p class="muted">其他电脑、平板：打开状态页，用上传框选文件即可。</p>`;
  return page('设置 · 录音收件箱', body);
}

function page(title, body, status = 200) {
  return new Response(`<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><meta name="robots" content="noindex">
<title>${esc(title)}</title><style>
body{font:16px/1.5 -apple-system,system-ui,sans-serif;max-width:720px;margin:0 auto;padding:16px;color:#1d1d1f;background:#fff}
@media(prefers-color-scheme:dark){body{color:#f2f2f7;background:#111}input,button{color:inherit;background:#222;border-color:#444}}
h1{font-size:22px} ul{list-style:none;padding:0} li{padding:10px 0;border-bottom:1px solid #8883}
.muted{color:#888;font-size:14px} .warn{color:#c33;font-size:14px} form.inline,form.hint{display:inline-block;margin:6px 0}
button,input{font:inherit;padding:4px 8px;border:1px solid #8886;border-radius:6px} summary{color:#888;font-size:14px;cursor:pointer}
</style></head><body><h1>${esc(title)}</h1>${body}
<script>for(const t of document.querySelectorAll('time[data-ms]')){const d=new Date(Number(t.dataset.ms));if(!isNaN(d))
t.textContent=d.toLocaleString('zh-CN',t.hasAttribute('data-t')?{hour:'2-digit',minute:'2-digit'}:{month:'numeric',day:'numeric',hour:'2-digit',minute:'2-digit'})}</script>
</body></html>`, { status, headers: { 'content-type': 'text/html; charset=utf-8', 'cache-control': 'no-store',
    'referrer-policy': 'no-referrer', 'x-frame-options': 'DENY' } });
}

// ------------------------------------------------------------------ helpers

async function listAll(env, prefix) {
  const out = [];
  let cursor;
  do {
    const r = await env.BUCKET.list({ prefix, cursor, include: ['customMetadata'], limit: 1000 });
    out.push(...r.objects);
    cursor = r.truncated ? r.cursor : undefined;
  } while (cursor && out.length < 20000);
  return out;
}

async function same(a, b) {
  if (!a || !b) return false;
  const x = enc.encode(a), y = enc.encode(b);
  if (x.byteLength !== y.byteLength) return false;
  return crypto.subtle.timingSafeEqual(x, y);
}

const pick = (m) => ({ name: m.name, received: m.received, size: m.size, device: m.device, hint: m.hint || '', ct: m.ct });
const bearer = (req) => (req.headers.get('authorization') || '').replace(/^Bearer\s+/i, '') || null;
const cookie = (req, k) => ((req.headers.get('cookie') || '').match(new RegExp('(?:^|;\\s*)' + k + '=([^;]+)')) || [])[1] || null;
const dec = (v) => { if (!v) return ''; try { return decodeURIComponent(v); } catch { return v; } };
const clean = (d) => (/^[a-z0-9_-]{1,32}$/.test(d) ? d : 'other');
const stamp = (ms) => new Date(ms).toISOString().replace(/[-:]/g, '').slice(0, 15);
const rand = (n) => Array.from(crypto.getRandomValues(new Uint8Array(n)), (b) => 'abcdefghijklmnopqrstuvwxyz0123456789'[b % 36]).join('');
const esc = (s) => String(s ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
const text = (s, status = 200) => new Response(s, { status, headers: { 'content-type': 'text/plain; charset=utf-8' } });
const json = (o) => new Response(JSON.stringify(o), { headers: { 'content-type': 'application/json' } });
const redirect = (to) => new Response(null, { status: 303, headers: { location: to } });
