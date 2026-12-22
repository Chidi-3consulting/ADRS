"""Tests for the Python disposal kit. Run with: python -m unittest discover -s tests"""

import json
import os
import sys
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from safedata_disposal import RecordNotFound, handle, make_handler, sign, verify_signature  # noqa: E402

SECRET = "a" * 64


def body(**fields):
    call = {"action": "delete", "record_reference": "CUST-1", "external_ref": "CUST-1",
            "dispatch_id": 7, "created_at": "2027-01-04T09:12:00+00:00"}
    call.update(fields)
    return json.dumps(call).encode()


class SignatureTests(unittest.TestCase):
    def test_good_signature_passes(self):
        raw = body()
        self.assertTrue(verify_signature(SECRET, raw, sign(SECRET, raw)))

    def test_changed_body_fails(self):
        raw = body()
        self.assertFalse(verify_signature(SECRET, body(record_reference="CUST-2"), sign(SECRET, raw)))

    def test_wrong_secret_or_missing_signature_fails(self):
        raw = body()
        self.assertFalse(verify_signature(SECRET, raw, sign("b" * 64, raw)))
        self.assertFalse(verify_signature(SECRET, raw, None))
        self.assertFalse(verify_signature("", raw, sign("", raw)))


class HandleTests(unittest.TestCase):
    def setUp(self):
        self.done = []
        self.actions = {"delete": lambda ref, call: self.done.append(("delete", ref)),
                        "anonymise": lambda ref, call: self.done.append(("anonymise", ref))}

    def call(self, raw, signature=None):
        return handle(SECRET, self.actions, raw, sign(SECRET, raw) if signature is None else signature)

    def test_runs_the_action(self):
        self.assertEqual(self.call(body()), (200, {"ok": True, "action": "delete"}))
        self.assertEqual(self.done, [("delete", "CUST-1")])

    def test_bad_signature_runs_nothing(self):
        status, _ = self.call(body(), signature="0" * 64)
        self.assertEqual(status, 401)
        self.assertEqual(self.done, [])

    def test_ping_needs_a_signature_and_touches_nothing(self):
        raw = body(action="ping", record_reference=None)
        self.assertEqual(self.call(raw)[0], 200)
        self.assertEqual(self.call(raw, signature="0" * 64)[0], 401)
        self.assertEqual(self.done, [])

    def test_unknown_or_unhandled_action_is_refused(self):
        self.assertEqual(self.call(body(action="shred"))[0], 400)
        self.assertEqual(self.call(body(action="archive"))[0], 400)

    def test_missing_reference_and_bad_json_are_refused(self):
        self.assertEqual(self.call(body(record_reference=""))[0], 400)
        self.assertEqual(self.call(b"not json")[0], 400)
        self.assertEqual(self.call(b"[1, 2]")[0], 400)

    def test_record_already_gone_counts_as_done(self):
        def gone(ref, call):
            raise RecordNotFound(ref)
        self.actions["delete"] = gone
        self.assertEqual(self.call(body()), (200, {"ok": True, "action": "delete", "already_done": True}))

    def test_failure_asks_safedata_to_try_again(self):
        def broken(ref, call):
            raise RuntimeError("database down")
        self.actions["delete"] = broken
        status, answer = self.call(body())
        self.assertEqual(status, 500)
        self.assertNotIn("database down", json.dumps(answer))


class ServerTests(unittest.TestCase):
    def setUp(self):
        self.done = []
        handler = make_handler(SECRET, {"delete": lambda ref, call: self.done.append(ref)}, path="/safedata")
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()

    def post(self, path, raw, signature):
        req = urllib.request.Request(self.url + path, data=raw, method="POST",
                                     headers={"Content-Type": "application/json", "X-SafeData-Signature": signature})
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:  # noqa: S310 - local test server
                return resp.status, json.loads(resp.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def test_signed_call_over_http(self):
        raw = body()
        self.assertEqual(self.post("/safedata", raw, sign(SECRET, raw)), (200, {"ok": True, "action": "delete"}))
        self.assertEqual(self.done, ["CUST-1"])

    def test_other_paths_and_bad_signatures(self):
        raw = body()
        self.assertEqual(self.post("/other", raw, sign(SECRET, raw))[0], 404)
        self.assertEqual(self.post("/safedata", raw, "0" * 64)[0], 401)
        self.assertEqual(self.done, [])


if __name__ == "__main__":
    unittest.main()
