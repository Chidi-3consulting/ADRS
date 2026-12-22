"""Run a SafeData disposal receiver with your own three functions.

    SAFEDATA_SIGNING_SECRET=... python example_server.py

Put it behind your HTTPS proxy and save its public address on the connected system in
SafeData. Replace the three functions with calls into your own database.
"""

import os
from http.server import ThreadingHTTPServer

from safedata_disposal import RecordNotFound, make_handler

CUSTOMERS = {"CUST-1042": {"name": "Ada Obi", "phone": "0800 000 0000"}}


def delete_record(reference, call):
    if CUSTOMERS.pop(reference, None) is None:
        raise RecordNotFound(reference)


def anonymise_record(reference, call):
    row = CUSTOMERS.get(reference)
    if row is None:
        raise RecordNotFound(reference)
    row.update(name=None, phone=None)


def archive_record(reference, call):
    if reference not in CUSTOMERS:
        raise RecordNotFound(reference)
    CUSTOMERS[reference]["archived"] = True


if __name__ == "__main__":
    secret = os.environ["SAFEDATA_SIGNING_SECRET"]
    port = int(os.environ.get("PORT", "8080"))
    handler = make_handler(secret, {
        "delete": delete_record,
        "anonymise": anonymise_record,
        "archive": archive_record,
    })
    print(f"Listening for SafeData disposal calls on port {port}")
    ThreadingHTTPServer(("0.0.0.0", port), handler).serve_forever()  # noqa: S104 - a server meant to be reached
