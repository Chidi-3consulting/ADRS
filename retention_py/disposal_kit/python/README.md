# Python receiver

`safedata_disposal.py` uses only the standard library. Copy it into your project.

```python
from http.server import ThreadingHTTPServer
from safedata_disposal import RecordNotFound, make_handler

def delete_record(reference, call):
    if not my_db.delete_customer(reference):
        raise RecordNotFound(reference)  # already gone counts as done

handler = make_handler(SECRET, {"delete": delete_record, "anonymise": ..., "archive": ...})
ThreadingHTTPServer(("0.0.0.0", 8080), handler).serve_forever()
```

Already have a web framework? Call `handle(secret, actions, raw_body, signature_header)` from
your own route and send back the status and JSON it returns. Pass the raw request bytes, not
re-encoded JSON, or the signature will not match.

Try it: `SAFEDATA_SIGNING_SECRET=... python example_server.py`

Tests: `python -m unittest discover -s tests`
