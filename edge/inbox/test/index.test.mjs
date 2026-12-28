// Runs the Worker against a bucket in memory: node --test edge/inbox/test/index.test.mjs
import assert from 'node:assert/strict';
import { timingSafeEqual } from 'node:crypto';
import test from 'node:test';

import worker from '../src/index.js';

crypto.subtle.timingSafeEqual ??= timingSafeEqual;   // only Workers have it here

class Bucket {
  objects = new Map();

  async put(key, body, { customMetadata = {}, httpMetadata = {} } = {}) {
    const bytes = Buffer.from(await new Response(body).arrayBuffer());
    const o = { key, bytes, size: bytes.length, customMetadata, httpMetadata };
    this.objects.set(key, o);
    return o;
  }

  async head(key) { return this.objects.get(key) ?? null; }

  async get(key) { return this.head(key); }

  async delete(key) { this.objects.delete(key); }

  async list({ prefix }) {
    return { objects: [...this.objects.values()].filter((o) => o.key.startsWith(prefix)), truncated: false };
  }
}

function inbox() {
  const env = { BUCKET: new Bucket(), UPLOAD_KEY: 'up', WIN_KEY: 'win' };
  const call = (method, path, key, body) => worker.fetch(
    new Request('https://inbox.test' + path, {
      method, body, headers: { authorization: `Bearer ${key}`, ...(typeof body === 'string' && { 'content-length': String(body.length) }) },
    }),
    env,
  );
  return {
    upload: async () => {
      assert.equal((await call('PUT', '/up', 'up', 'audio')).status, 200);
      return (await env.BUCKET.list({ prefix: 'meta/' })).objects.at(-1).key.slice(5);
    },
    queue: async () => (await call('GET', '/api/queue', 'win')).json(),
    done: async (id, report) => (await call('POST', `/api/done/${id}`, 'win', JSON.stringify(report))).json(),
    hint: async (id, start) => call('POST', `/hint/${id}`, 'up', new URLSearchParams({ start })),
    page: async () => (await call('GET', '/', 'up')).text(),
  };
}

const summary = { start: 1000, end: 61000, lines: 3, source: 'user_hint', unc: '' };

test('a failed change of the start time leaves the recording fused', async () => {
  const box = inbox();
  const id = await box.upload();
  await box.done(id, { state: 'fused', op: 'ingest', hint: '', summary });
  await box.hint(id, '@5000');
  assert.deepEqual((await box.queue()).map((q) => [q.op, q.hint]), [['retime', '@5000']]);

  const res = await box.done(id, { state: 'failed', op: 'retime', hint: '@5000', error: 'overlaps another recording' });
  assert.equal(res.state, 'fused');
  assert.deepEqual(await box.queue(), []);
  const page = await box.page();
  assert.match(page, /改时间失败：overlaps another recording/);
  assert.match(page, /data-ms="1000"/);                    // still at its old time
  assert.match(page, new RegExp(`action="/hint/${id}"`));  // and the time can be changed again
  assert.doesNotMatch(page, /\/retry\//);

  await box.hint(id, '@7000');
  await box.done(id, { state: 'fused', op: 'retime', hint: '@7000', summary: { ...summary, start: 7000 } });
  const after = await box.page();
  assert.match(after, /data-ms="7000"/);
  assert.doesNotMatch(after, /改时间失败/);
});

test('a recording that could not be taken in can be retried', async () => {
  const box = inbox();
  const id = await box.upload();
  const res = await box.done(id, { state: 'failed', op: 'ingest', hint: '', error: 'no speech' });
  assert.equal(res.state, 'failed');
  assert.match(await box.page(), new RegExp(`action="/retry/${id}"`));
});

test('a start time typed while WIN was working is not lost', async () => {
  const box = inbox();
  const id = await box.upload();
  await box.hint(id, '@9000');
  const res = await box.done(id, { state: 'fused', op: 'ingest', hint: '', summary });
  assert.equal(res.state, 'retiming');
  assert.deepEqual((await box.queue()).map((q) => [q.op, q.hint]), [['retime', '@9000']]);
});
