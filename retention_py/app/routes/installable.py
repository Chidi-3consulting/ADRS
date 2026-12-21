"""SafeData as an installable app: the web app manifest, the service worker and the offline page.

Browsers on Android, iPhone, Windows and Mac can add SafeData to the home screen or the dock from
the same code; no app store is involved.

The service worker keeps only the offline page and public static files (fonts, icons, CSS and
scripts served from /static). It never stores a signed-in page or an API answer: SafeData holds a
company's retention register and audit trail, and those must not outlive a session on a shared
device. When the network is down, a page request gets the offline page instead.

The cache name carries a fingerprint of the static files, so each deploy that changes one of them
gets a fresh cache, and the old one is deleted when the new worker takes over.
"""

import hashlib
import json
import os
from functools import lru_cache
from pathlib import Path

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, Response
from fastapi.templating import Jinja2Templates

APP_NAME = "SafeData"
THEME_COLOUR = "#0B1426"  # the navy of the app icon

_APP_DIR = Path(__file__).resolve().parent.parent
STATIC_DIR = _APP_DIR / "static"
templates = Jinja2Templates(directory=str(_APP_DIR / "templates"))
router = APIRouter()

# Files the offline page needs, cached when the worker installs.
SHELL_FILES = (
    "/static/css/fonts.css",
    "/static/fonts/ibm-plex-sans-latin-400-normal.woff2",
    "/static/fonts/ibm-plex-sans-latin-600-normal.woff2",
    "/static/brand/safedata-mark-dark.svg",
    "/static/img/app/icon-192.png",
)


def static_fingerprint(static_dir: Path = STATIC_DIR) -> str:
    """A short hash of every static file's path and content."""
    digest = hashlib.sha256()
    for path in sorted(p for p in static_dir.rglob("*") if p.is_file()):
        digest.update(str(path.relative_to(static_dir)).encode())
        digest.update(path.read_bytes())
    return digest.hexdigest()[:12]


@lru_cache(maxsize=1)
def _version() -> str:
    return os.getenv("SAFEDATA_STATIC_VERSION") or static_fingerprint()


def manifest() -> dict:
    return {
        "id": "/",
        "name": APP_NAME,
        "short_name": APP_NAME,
        "description": "Retention clocks, disposal approvals and a signed audit trail for your records.",
        "start_url": "/dashboard",
        "scope": "/",
        "display": "standalone",
        "orientation": "any",
        "background_color": THEME_COLOUR,
        "theme_color": THEME_COLOUR,
        "categories": ["business", "productivity"],
        "icons": [
            {"src": "/static/img/app/icon-192.png", "sizes": "192x192", "type": "image/png", "purpose": "any"},
            {"src": "/static/img/app/icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "any"},
            {"src": "/static/img/app/icon-maskable-512.png", "sizes": "512x512", "type": "image/png",
             "purpose": "maskable"},
        ],
    }


_WORKER = """// SafeData service worker (retention_py/app/routes/installable.py).
// Keeps only the offline page and public static files. Never stores a signed-in page or an API answer.
'use strict';
const CACHE = 'sd-shell-' + %(version)s;
const OFFLINE = '/offline';
const SHELL = %(shell)s;

self.addEventListener('install', (event) => {
  event.waitUntil(caches.open(CACHE).then((cache) => cache.addAll([OFFLINE, ...SHELL])).then(() => self.skipWaiting()));
});

self.addEventListener('activate', (event) => {
  event.waitUntil(
    caches.keys()
      .then((names) => names.filter((n) => n.startsWith('sd-shell-') && n !== CACHE))
      .then((old) => Promise.all(old.map((n) => caches.delete(n))))
      .then(() => self.clients.claim())
  );
});

self.addEventListener('fetch', (event) => {
  const request = event.request;
  if (request.method !== 'GET') return;
  const url = new URL(request.url);
  if (url.origin !== self.location.origin) return;

  if (url.pathname.startsWith('/static/')) {
    // Public files: answer from the cache at once and refresh it in the background.
    event.respondWith(caches.open(CACHE).then((cache) => cache.match(request).then((cached) => {
      const fresh = fetch(request).then((response) => {
        if (response.ok) cache.put(request, response.clone());
        return response;
      });
      return cached || fresh;
    })));
    return;
  }

  if (request.mode === 'navigate') {
    // Pages always come from the network; only when it is down does the offline page show.
    event.respondWith(fetch(request).catch(() => caches.match(OFFLINE)));
  }
  // Everything else (API calls, exports) goes to the network untouched.
});
"""


def worker_script(version: str) -> str:
    return _WORKER % {"version": json.dumps(version), "shell": json.dumps(list(SHELL_FILES))}


@router.get("/manifest.webmanifest")
def web_manifest():
    return Response(json.dumps(manifest(), indent=2), media_type="application/manifest+json")


@router.get("/sw.js")
def service_worker():
    return Response(worker_script(_version()), media_type="text/javascript",
                    headers={"Service-Worker-Allowed": "/"})


@router.get("/offline", response_class=HTMLResponse)
def offline_page(request: Request):
    return templates.TemplateResponse(request=request, name="offline.html", context={})
