'use strict';
// Run with: node --test
const test = require('node:test');
const assert = require('node:assert');
const http = require('node:http');
const { RecordNotFound, createHandler, handle, sign, verifySignature } = require('../safedata-disposal');

const SECRET = 'a'.repeat(64);
const body = (fields = {}) => Buffer.from(JSON.stringify({
  action: 'delete', record_reference: 'CUST-1', external_ref: 'CUST-1', dispatch_id: 7,
  created_at: '2027-01-04T09:12:00+00:00', ...fields,
}));

test('signatures', () => {
  const raw = body();
  assert.ok(verifySignature(SECRET, raw, sign(SECRET, raw)));
  assert.ok(!verifySignature(SECRET, body({ record_reference: 'CUST-2' }), sign(SECRET, raw)));
  assert.ok(!verifySignature(SECRET, raw, sign('b'.repeat(64), raw)));
  assert.ok(!verifySignature(SECRET, raw, undefined));
  assert.ok(!verifySignature(SECRET, raw, 'short'));
});

test('handle runs the action and refuses bad calls', async () => {
  const done = [];
  const actions = { delete: async (ref) => done.push(ref) };
  const call = (raw, sig) => handle(SECRET, actions, raw, sig === undefined ? sign(SECRET, raw) : sig);
  assert.deepStrictEqual(await call(body()), { status: 200, answer: { ok: true, action: 'delete' } });
  assert.deepStrictEqual(done, ['CUST-1']);
  assert.strictEqual((await call(body(), '0'.repeat(64))).status, 401);
  assert.strictEqual((await call(body({ action: 'ping', record_reference: null }))).status, 200);
  assert.strictEqual((await call(body({ action: 'archive' }))).status, 400);
  assert.strictEqual((await call(body({ record_reference: '' }))).status, 400);
  assert.strictEqual((await call(Buffer.from('nope'))).status, 400);
  assert.deepStrictEqual(done, ['CUST-1']);
});

test('a record already gone counts as done; a failure asks for a retry', async () => {
  const gone = { delete: async (ref) => { throw new RecordNotFound(ref); } };
  assert.deepStrictEqual((await handle(SECRET, gone, body(), sign(SECRET, body()))).answer,
    { ok: true, action: 'delete', already_done: true });
  const broken = { delete: async () => { throw new Error('database down'); } };
  const r = await handle(SECRET, broken, body(), sign(SECRET, body()));
  assert.strictEqual(r.status, 500);
  assert.ok(!JSON.stringify(r.answer).includes('database down'));
});

test('over http', async () => {
  const done = [];
  const server = http.createServer(createHandler(SECRET, { delete: async (ref) => done.push(ref) }, '/safedata'));
  await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve));
  const url = `http://127.0.0.1:${server.address().port}`;
  const post = async (path, raw, sig) => {
    const r = await fetch(url + path, { method: 'POST', body: raw, headers: { 'X-SafeData-Signature': sig } });
    return r.status;
  };
  try {
    const raw = body();
    assert.strictEqual(await post('/safedata', raw, sign(SECRET, raw)), 200);
    assert.strictEqual(await post('/other', raw, sign(SECRET, raw)), 404);
    assert.strictEqual(await post('/safedata', raw, '0'.repeat(64)), 401);
    assert.deepStrictEqual(done, ['CUST-1']);
  } finally {
    server.close();
  }
});
