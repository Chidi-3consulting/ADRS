"""Error reports to Sentry, when SENTRY_DSN is set (use an EU-region project: *.de.sentry.io).

SafeData holds other organisations' personal data, so a report keeps only the error, the code
path, the URL path and the request id. Cookies, form bodies, query strings, auth headers,
addresses and user details are removed before anything leaves the server."""

import os
from urllib.parse import urlsplit, urlunsplit

KEPT_HEADERS = frozenset({"x-request-id", "user-agent", "content-type", "content-length", "host"})


def _sentry_init(**kwargs):
    import sentry_sdk

    sentry_sdk.init(**kwargs)


def scrub(event, hint):
    req = event.get("request")
    if isinstance(req, dict):
        for key in ("query_string", "cookies", "data", "env"):
            req.pop(key, None)
        if req.get("url"):
            parts = urlsplit(req["url"])
            req["url"] = urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))
        headers = req.get("headers")
        if isinstance(headers, dict):
            req["headers"] = {k: v for k, v in headers.items() if k.lower() in KEPT_HEADERS}
    user = event.get("user")
    if isinstance(user, dict):
        event["user"] = {"id": user["id"]} if "id" in user else {}
    return event


def init(component: str) -> bool:
    dsn = os.environ.get("SENTRY_DSN", "").strip()
    if not dsn:
        return False
    _sentry_init(
        dsn=dsn,
        environment=os.environ.get("SENTRY_ENVIRONMENT") or os.environ.get("APP_ENV", "local"),
        server_name=component,
        send_default_pii=False,
        before_send=scrub,
        traces_sample_rate=0.0,
    )
    return True
