'use strict';
/**
 * Receive SafeData's disposal calls in your own system (Node 18 or newer, no packages).
 *
 * SafeData posts JSON such as
 *   {"action":"delete","record_reference":"CUST-1042","external_ref":"CUST-1042",
 *    "dispatch_id":381,"created_at":"2027-01-04T09:12:00+00:00"}
 * with the header X-SafeData-Signature: hex HMAC-SHA256 of the raw body, keyed with the
 * signing secret shown on the connected system's page in SafeData.
 *
 * action is delete, anonymise, archive or ping (a test call). Answer 2xx once the work is
 * done. Anything else makes SafeData try again later, so a repeat must be safe: throw
 * RecordNotFound when the record is already gone and the call counts as done.
 */
const crypto = require('node:crypto');

const SIGNATURE_HEADER = 'x-safedata-signature';
const ACTIONS = ['delete', 'anonymise', 'archive'];
const MAX_BODY_BYTES = 64 * 1024;

class RecordNotFound extends Error {}

function sign(secret, body) {
  return crypto.createHmac('sha256', secret).update(body).digest('hex');
}

function verifySignature(secret, body, signature) {
  if (!secret || typeof signature !== 'string' || !signature) return false;
  const expected = Buffer.from(sign(secret, body), 'utf8');
  const given = Buffer.from(signature.trim().toLowerCase(), 'utf8');
  return expected.length === given.length && crypto.timingSafeEqual(expected, given);
}

/** Check one call and run its action. Resolves to {status, answer}. */
async function handle(secret, actions, body, signature) {
  if (!verifySignature(secret, body, signature)) {
    return { status: 401, answer: { ok: false, error: 'bad_signature' } };
  }
  let call;
  try {
    call = JSON.parse(Buffer.from(body).toString('utf8'));
  } catch (e) {
    return { status: 400, answer: { ok: false, error: 'bad_json' } };
  }
  if (!call || typeof call !== 'object' || Array.isArray(call)) {
    return { status: 400, answer: { ok: false, error: 'bad_json' } };
  }
  if (call.action === 'ping') return { status: 200, answer: { ok: true, action: 'ping' } };
  if (!ACTIONS.includes(call.action) || typeof actions[call.action] !== 'function') {
    return { status: 400, answer: { ok: false, error: 'unknown_action' } };
  }
  if (typeof call.record_reference !== 'string' || !call.record_reference) {
    return { status: 400, answer: { ok: false, error: 'no_reference' } };
  }
  try {
    await actions[call.action](call.record_reference, call);
  } catch (e) {
    if (e instanceof RecordNotFound) {
      return { status: 200, answer: { ok: true, action: call.action, already_done: true } };
    }
    return { status: 500, answer: { ok: false, error: 'action_failed' } };
  }
  return { status: 200, answer: { ok: true, action: call.action } };
}

/** A listener for http.createServer that answers SafeData's calls on `path`. */
function createHandler(secret, actions, path = '/') {
  return (req, res) => {
    const reply = (status, answer) => {
      const raw = JSON.stringify(answer);
      res.writeHead(status, { 'Content-Type': 'application/json', 'Content-Length': Buffer.byteLength(raw) });
      res.end(raw);
    };
    if (req.method !== 'POST' || req.url.split('?')[0] !== path) return reply(404, { ok: false, error: 'not_found' });
    const chunks = [];
    let size = 0;
    let tooBig = false;
    req.on('data', (chunk) => {
      size += chunk.length;
      if (size > MAX_BODY_BYTES) { tooBig = true; return; }
      chunks.push(chunk);
    });
    req.on('end', async () => {
      if (tooBig) return reply(413, { ok: false, error: 'too_large' });
      const { status, answer } = await handle(secret, actions, Buffer.concat(chunks), req.headers[SIGNATURE_HEADER]);
      reply(status, answer);
    });
  };
}

module.exports = { ACTIONS, RecordNotFound, SIGNATURE_HEADER, createHandler, handle, sign, verifySignature };
