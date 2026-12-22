'use strict';
// Run a SafeData disposal receiver:  SAFEDATA_SIGNING_SECRET=... node example-server.js
// Put it behind your HTTPS proxy, save its public address on the connected system in
// SafeData, and replace the three functions with calls into your own database.
const http = require('node:http');
const { RecordNotFound, createHandler } = require('./safedata-disposal');

const customers = new Map([['CUST-1042', { name: 'Ada Obi', phone: '0800 000 0000' }]]);

const actions = {
  async delete(reference) {
    if (!customers.delete(reference)) throw new RecordNotFound(reference);
  },
  async anonymise(reference) {
    const row = customers.get(reference);
    if (!row) throw new RecordNotFound(reference);
    row.name = null;
    row.phone = null;
  },
  async archive(reference) {
    const row = customers.get(reference);
    if (!row) throw new RecordNotFound(reference);
    row.archived = true;
  },
};

const secret = process.env.SAFEDATA_SIGNING_SECRET;
if (!secret) throw new Error('Set SAFEDATA_SIGNING_SECRET to the secret shown in SafeData.');
const port = Number(process.env.PORT || 8080);
http.createServer(createHandler(secret, actions)).listen(port, () => {
  console.log(`Listening for SafeData disposal calls on port ${port}`);
});
