# Node receiver

`safedata-disposal.js` needs Node 18 or newer and no packages. Copy it into your project.

```js
const http = require('node:http');
const { RecordNotFound, createHandler } = require('./safedata-disposal');

const actions = {
  async delete(reference) {
    if (!(await db.deleteCustomer(reference))) throw new RecordNotFound(reference);
  },
  async anonymise(reference) { /* ... */ },
  async archive(reference) { /* ... */ },
};
http.createServer(createHandler(process.env.SAFEDATA_SIGNING_SECRET, actions)).listen(8080);
```

Using Express or another framework? Read the raw body (for example `express.raw({ type: 'application/json' })`),
then call `handle(secret, actions, rawBody, req.get('X-SafeData-Signature'))` and send back the
status and answer it returns.

Try it: `SAFEDATA_SIGNING_SECRET=... node example-server.js`

Tests: `node --test`
