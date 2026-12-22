"""Receive SafeData's disposal calls in your own system.

When a record reaches the end of its retention period in SafeData, SafeData posts a signed
call to the address saved on your connected system::

    POST <your address>
    Content-Type: application/json
    X-SafeData-Signature: <hex HMAC-SHA256 of the raw body, keyed with your signing secret>

    {"action": "delete", "record_reference": "CUST-1042", "external_ref": "CUST-1042",
     "dispatch_id": 381, "created_at": "2027-01-04T09:12:00+00:00"}

``action`` is ``delete``, ``anonymise``, ``archive`` or ``ping`` (a test call from the
connected system's page). Answer with any 2xx once your system has done the work. Anything
else, or no answer, makes SafeData try again later, so a repeat of the same call must be
safe: this kit treats a record you no longer have as already done.

Only the Python standard library is used. Copy this file into your project, or run
``example_server.py`` as it is.
"""

from __future__ import annotations

import hashlib
import hmac
import json
from http.server import BaseHTTPRequestHandler
from typing import Callable, Mapping

SIGNATURE_HEADER = "X-SafeData-Signature"
ACTIONS = ("delete", "anonymise", "archive")
MAX_BODY_BYTES = 64 * 1024


class RecordNotFound(Exception):
    """Raise from an action when the record is not in your system. The call counts as done."""


def sign(secret: str, body: bytes) -> str:
    """The signature SafeData sends for ``body``."""
    return hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()


def verify_signature(secret: str, body: bytes, signature: str | None) -> bool:
    """True when ``signature`` was made with ``secret`` over exactly ``body``."""
    if not secret or not signature:
        return False
    return hmac.compare_digest(sign(secret, body), signature.strip().lower())


def handle(secret: str, actions: Mapping[str, Callable[[str, dict], object]],
           body: bytes, signature: str | None) -> tuple[int, dict]:
    """Check one call and run the matching action. Returns (HTTP status, JSON answer).

    ``actions`` maps ``delete``, ``anonymise`` and ``archive`` to functions that take the
    record reference and the whole call. Leave one out and that action is refused with 400.
    """
    if not verify_signature(secret, body, signature):
        return 401, {"ok": False, "error": "bad_signature"}
    try:
        call = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return 400, {"ok": False, "error": "bad_json"}
    if not isinstance(call, dict):
        return 400, {"ok": False, "error": "bad_json"}
    action = call.get("action")
    if action == "ping":
        return 200, {"ok": True, "action": "ping"}
    if action not in ACTIONS or action not in actions:
        return 400, {"ok": False, "error": "unknown_action"}
    reference = call.get("record_reference")
    if not isinstance(reference, str) or not reference:
        return 400, {"ok": False, "error": "no_reference"}
    try:
        actions[action](reference, call)
    except RecordNotFound:
        return 200, {"ok": True, "action": action, "already_done": True}
    except Exception:  # noqa: BLE001 - any failure means "try again later"
        return 500, {"ok": False, "error": "action_failed"}
    return 200, {"ok": True, "action": action}


def make_handler(secret: str, actions: Mapping[str, Callable[[str, dict], object]],
                 path: str = "/") -> type[BaseHTTPRequestHandler]:
    """A request handler for ``http.server`` that answers SafeData's calls on ``path``."""

    class SafeDataDisposalHandler(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802 - http.server's name
            if self.path.split("?", 1)[0] != path:
                return self._answer(404, {"ok": False, "error": "not_found"})
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                length = -1
            if length < 0 or length > MAX_BODY_BYTES:
                return self._answer(413, {"ok": False, "error": "too_large"})
            body = self.rfile.read(length)
            status, answer = handle(secret, actions, body, self.headers.get(SIGNATURE_HEADER))
            self._answer(status, answer)

        def _answer(self, status: int, answer: dict) -> None:
            raw = json.dumps(answer).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, fmt, *args):  # keep record references out of the console
            pass

    return SafeDataDisposalHandler
