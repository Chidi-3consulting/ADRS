# SafeData disposal kit

When a record reaches the end of its retention period, SafeData disposes of its own copy and
then tells your systems to do the same. Each connected system with an address gets a signed
call. This kit receives those calls, checks the signature and runs your code.

| Folder | For |
|---|---|
| [`python/`](python/) | Python 3.9 or newer, standard library only |
| [`node/`](node/) | Node 18 or newer, no packages |

## The call

```
POST <the address saved on the connected system>
Content-Type: application/json
X-SafeData-Signature: <hex HMAC-SHA256 of the raw body, keyed with your signing secret>

{"action": "delete", "record_reference": "CUST-1042", "external_ref": "CUST-1042",
 "dispatch_id": 381, "created_at": "2027-01-04T09:12:00+00:00"}
```

- `action` is `delete`, `anonymise`, `archive`, or `ping` for a test call.
- `record_reference` is the reference your system gave SafeData for the record. For
  `anonymise` it is still your original reference, so you can find the row.
- `dispatch_id` stays the same when SafeData repeats a call, so you can log it or skip a repeat.

## What to answer

- Any 2xx once the work is done. SafeData marks the disposal confirmed.
- Anything else, or no answer within 20 seconds, and SafeData tries again (three tries in all,
  about ten minutes apart). After the last try it tells your administrators and DPO.
- A repeat must be safe. The kit treats "record not found" as already done.

## Set up

1. In SafeData, open **Integrations → Connected systems**, add or edit the system and save
   your receiver's public HTTPS address. SafeData only calls public addresses.
2. Copy the **signing secret** from the same page into your server's settings as
   `SAFEDATA_SIGNING_SECRET`. Keep it on the server only.
3. Replace the three example functions with calls into your own database and start the server.
4. Press **Send a test call** on the system's page. A green message means you are ready.

If the secret leaks, press **Make a new secret** and update your server. The old secret stops
working at once.
