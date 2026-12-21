"""SafeData as an installable app (app/routes/installable.py): manifest, icons, service worker and
offline page. The worker must never keep a signed-in page or an API answer on the device."""
import json
import struct
from pathlib import Path

from app.routes import installable

APP = Path(__file__).resolve().parents[1] / "app"
STATIC = APP / "static"
TEMPLATES = APP / "templates"


def _png_size(path: Path):
    head = path.read_bytes()[:24]
    assert head[:8] == b"\x89PNG\r\n\x1a\n", path
    return struct.unpack(">II", head[16:24])


def test_the_manifest_is_public_and_names_an_installable_app(client):
    r = client.get("/manifest.webmanifest")
    assert r.status_code == 200 and r.headers["content-type"].startswith("application/manifest+json")
    data = json.loads(r.text)
    assert data["name"] == "SafeData" and data["display"] == "standalone" and data["scope"] == "/"
    sizes = {(i["sizes"], i["purpose"]) for i in data["icons"]}
    assert ("192x192", "any") in sizes and ("512x512", "any") in sizes and ("512x512", "maskable") in sizes


def test_every_icon_the_manifest_and_pages_name_exists_at_its_stated_size():
    for icon in installable.manifest()["icons"]:
        w, h = _png_size(STATIC / icon["src"].removeprefix("/static/"))
        assert f"{w}x{h}" == icon["sizes"]
    assert _png_size(STATIC / "img/app/apple-touch-icon.png") == (180, 180)
    assert _png_size(STATIC / "img/app/favicon-32.png") == (32, 32)
    for path in installable.SHELL_FILES:
        assert (STATIC / path.removeprefix("/static/")).is_file(), path


def test_the_service_worker_is_public_and_covers_the_whole_app(client):
    r = client.get("/sw.js")
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/javascript")
    assert r.headers["service-worker-allowed"] == "/"
    assert "no-cache" in r.headers["cache-control"]  # the browser checks for a new worker each visit


def test_the_worker_keeps_only_static_files_and_the_offline_page():
    """Pages and API answers go to the network every time; nothing private lands on the device."""
    script = installable.worker_script("v1")
    assert script.count("cache.put(") == 1
    static_branch = script.split("if (url.pathname.startsWith('/static/'))")[1].split("return;")[0]
    assert "cache.put(request" in static_branch
    navigate = script.split("if (request.mode === 'navigate')")[1]
    assert "fetch(request).catch(() => caches.match(OFFLINE))" in navigate
    assert "if (request.method !== 'GET') return;" in script
    assert "url.origin !== self.location.origin" in script


def test_the_cache_name_changes_when_a_static_file_changes(tmp_path):
    (tmp_path / "a.css").write_text("body{}")
    first = installable.static_fingerprint(tmp_path)
    (tmp_path / "a.css").write_text("body{color:red}")
    assert installable.static_fingerprint(tmp_path) != first


def test_the_offline_page_is_public_and_holds_nothing_about_the_user(client, make_user, login_as):
    signed_out = client.get("/offline", follow_redirects=False)
    assert signed_out.status_code == 200 and "You're offline" in signed_out.text
    user = make_user("owner", email="ngozi.adeyemi@test.local")
    login_as(client, user)
    signed_in = client.get("/offline", follow_redirects=False)
    assert signed_in.status_code == 200
    assert "ngozi" not in signed_in.text.lower() and user.name not in signed_in.text


def test_every_page_with_its_own_head_offers_the_app():
    heads = [p for p in TEMPLATES.rglob("*.html") if "<head>" in p.read_text(encoding="utf-8")]
    assert len(heads) >= 5
    for page in heads:
        text = page.read_text(encoding="utf-8")
        assert '{% include "_app_head.html" %}' in text, page.name
        assert 'name="theme-color"' not in text, page.name  # one colour, from the partial


def test_the_install_button_stays_hidden_until_the_browser_offers_it():
    layout = (TEMPLATES / "layout.html").read_text(encoding="utf-8")
    assert "data-sd-install hidden" in layout and "data-sd-install-ios hidden" in layout
    js = (STATIC / "js" / "sd-install.js").read_text(encoding="utf-8")
    assert "beforeinstallprompt" in js and "register(base + '/sw.js'" in js
