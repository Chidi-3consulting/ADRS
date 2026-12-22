#!/usr/bin/env python3
"""A small load test with no packages to install: many clients ask for pages at once.

    python tools/load_test.py https://staging.example.com /status /developers --clients 20 --seconds 60
    python tools/load_test.py https://staging.example.com /dashboard --cookie "session=..." --clients 10
    python tools/load_test.py https://staging.example.com /api/v1/dashboard/metrics \\
        --header "X-API-Key: ..." --clients 10

Each client asks for the paths in turn, as fast as answers come back, for the given time.
It prints, per path, how many answers came back, how many were errors (no answer or 5xx), and
the 50th, 95th and 99th percentile times. Run it against staging, never against a live
customer's site: it is meant to push the server hard. Use a key with the read permission only.
"""

from __future__ import annotations

import argparse
import json
import ssl
import statistics
import threading
import time
import urllib.error
import urllib.request
from collections import defaultdict


def percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    k = max(0, min(len(ordered) - 1, round(pct / 100 * len(ordered) + 0.5) - 1))
    return ordered[k]


def run(
    base: str, paths: list[str], clients: int, seconds: float, headers: dict, body: bytes | None, insecure: bool = False
) -> dict:
    if not base.startswith(("http://", "https://")):
        raise ValueError("the site must start with http:// or https://")
    stop = time.monotonic() + seconds
    times: dict[str, list[float]] = defaultdict(list)
    errors: dict[str, int] = defaultdict(int)
    codes: dict[str, dict[int, int]] = defaultdict(lambda: defaultdict(int))
    lock = threading.Lock()
    ctx = ssl._create_unverified_context() if insecure else None  # noqa: S323 - opt-in, for self-signed staging

    def client(n: int) -> None:
        i = n
        while time.monotonic() < stop:
            path = paths[i % len(paths)]
            i += 1
            req = urllib.request.Request(  # noqa: S310 - http(s) only, checked in run()
                base.rstrip("/") + path, data=body, headers=headers, method="POST" if body is not None else "GET"
            )
            start = time.perf_counter()
            code = 0
            try:
                with urllib.request.urlopen(req, timeout=30, context=ctx) as resp:  # noqa: S310 - the tester's own URL
                    resp.read()
                    code = resp.status
            except urllib.error.HTTPError as e:
                code = e.code
            except (urllib.error.URLError, TimeoutError, ConnectionError, OSError):
                code = 0
            took = time.perf_counter() - start
            with lock:
                codes[path][code] += 1
                if code == 0 or code >= 500:
                    errors[path] += 1
                else:
                    times[path].append(took)

    threads = [threading.Thread(target=client, args=(n,), daemon=True) for n in range(clients)]
    began = time.monotonic()
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    elapsed = time.monotonic() - began
    report = {"clients": clients, "seconds": round(elapsed, 1), "paths": {}}
    for path in paths:
        ok = times[path]
        total = len(ok) + errors[path]
        report["paths"][path] = {
            "answers": total,
            "per_second": round(total / elapsed, 1) if elapsed else 0,
            "errors": errors[path],
            "status_codes": dict(codes[path]),
            "p50_ms": round(percentile(ok, 50) * 1000, 1),
            "p95_ms": round(percentile(ok, 95) * 1000, 1),
            "p99_ms": round(percentile(ok, 99) * 1000, 1),
            "mean_ms": round(statistics.fmean(ok) * 1000, 1) if ok else 0,
        }
    return report


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("base", help="the site, for example https://staging.example.com")
    ap.add_argument("paths", nargs="+", help="paths to ask for in turn")
    ap.add_argument("--clients", type=int, default=10)
    ap.add_argument("--seconds", type=float, default=30)
    ap.add_argument("--header", action="append", default=[], help='"Name: value", may repeat')
    ap.add_argument("--cookie", help="a Cookie header value, for signed-in pages")
    ap.add_argument("--post", help="a JSON file to POST to every path instead of GET")
    ap.add_argument("--insecure", action="store_true", help="accept a self-signed staging certificate")
    args = ap.parse_args()
    headers = {"User-Agent": "launch-load-test/1"}
    for h in args.header:
        name, _, value = h.partition(":")
        headers[name.strip()] = value.strip()
    if args.cookie:
        headers["Cookie"] = args.cookie
    body = None
    if args.post:
        with open(args.post, "rb") as f:
            body = f.read()
        headers.setdefault("Content-Type", "application/json")
    print(json.dumps(run(args.base, args.paths, args.clients, args.seconds, headers, body, args.insecure), indent=2))


if __name__ == "__main__":
    main()
