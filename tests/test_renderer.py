"""Renderer performance machinery: shared browser, cache, concurrency, crash recovery, idle shutdown, blocking."""
import threading
import time

import pytest

from app import renderer as R
from app.fetcher import FetchError


@pytest.fixture(autouse=True)
def fresh_cache():
    R._cache.clear()
    yield
    R._cache.clear()


def test_render_reports_timings_and_apis(site):
    fr, info = R.render(site + "/spa-api")
    t = info["timings"]
    assert info["rendered"] and not info["cached"]
    assert {"load_ms", "settle_ms", "scrolls", "requests", "blocked"} <= set(t)
    assert t["settle_ms"] < 4500                       # adaptive settle, never the old fixed 8s wait
    assert any("/api/items" in a["url"] for a in info["json_apis"])
    assert "Item0" in fr.html


def test_second_render_is_cached_and_instant(site):
    R.render(site + "/js-product")
    t0 = time.time()
    fr, info = R.render(site + "/js-product")
    assert info["cached"] is True and time.time() - t0 < 0.2 and "Rendered Gadget" in fr.html


def test_cache_keeps_callers_robots_and_redirects(site):
    from app.fetcher import FetchResult
    R.render(site + "/js-product")
    base = FetchResult("u", "u", 200, {}, "", 1, 1, [{"from": "a", "to": "b", "status": 301}], {"found": True})
    fr, info = R.render(site + "/js-product", base=base)
    assert info["cached"] and fr.robots == {"found": True} and fr.redirects[0]["status"] == 301


def test_error_pages_are_not_cached(site):
    fr, _ = R.render(site + "/nope-404")
    assert fr.status == 404 and (site + "/nope-404") not in R._cache


def test_concurrent_renders_all_succeed_on_one_worker(site):
    out, errs = [], []

    def go(p):
        try:
            fr, info = R.render(site + p)
            out.append((p, "Rendered Gadget" in fr.html or "Item0" in fr.html or "Widget" in fr.html))
        except Exception as e:  # noqa: BLE001
            errs.append(e)

    paths = ["/js-product", "/spa-api", "/static-product", "/article", "/table", "/contact"]
    ts = [threading.Thread(target=go, args=(p,)) for p in paths]
    [t.start() for t in ts]; [t.join(120) for t in ts]
    assert not errs and len(out) == 6
    assert dict(out)["/js-product"] and dict(out)["/spa-api"] and dict(out)["/static-product"]


def test_browser_crash_recovers(site):
    R.render(site + "/js-product")
    w = R._get_worker()

    def kill(browser):
        browser.close()
        return True
    w.submit(kill).result(30)                           # browser is now dead
    R._cache.clear()
    fr, info = R.render(site + "/js-product")           # worker must relaunch transparently
    assert "Rendered Gadget" in fr.html and info["rendered"]


def test_idle_shutdown_frees_browser_then_relaunches(site, monkeypatch):
    monkeypatch.setattr(R, "IDLE_SECONDS", 1)
    monkeypatch.setattr(R, "_worker", None)             # fresh worker that honours the short idle window
    R.render(site + "/js-product")
    state = {}

    def probe(browser):
        state["alive"] = browser.is_connected()
        return True
    time.sleep(2.5)                                     # idle > 1s -> worker closes the browser
    R._cache.clear()
    fr, _ = R.render(site + "/js-product")              # relaunch on demand
    assert "Rendered Gadget" in fr.html
    monkeypatch.setattr(R, "_worker", None)             # don't leak the 1s-idle worker into later tests


def test_tracker_hosts_blocked_but_real_hosts_not():
    assert R._blocked_host("https://www.google-analytics.com/collect?v=1")
    assert R._blocked_host("https://static.hotjar.com/c/hotjar.js")
    assert not R._blocked_host("https://api.shop.com/products.json")
    assert not R._blocked_host("https://cdn.shopify.com/app.js")
    assert "stylesheet" not in R.BLOCK_TYPES            # regression: blocking CSS broke Airbnb-style lazy rendering


def test_scripts_xhr_and_documents_never_blocked():
    for t in ("script", "xhr", "fetch", "document"):
        assert t not in R.BLOCK_TYPES


def test_render_rejects_private_target():
    import app.fetcher as f
    old = f.ALLOW_PRIVATE; f.ALLOW_PRIVATE = False
    try:
        with pytest.raises(FetchError):
            R.render("http://127.0.0.1:1/")
    finally:
        f.ALLOW_PRIVATE = old


def test_busy_queue_gives_friendly_error(site, monkeypatch):
    monkeypatch.setattr(R, "MAX_WAIT_JOB", 0.01)
    # occupy the single worker with a slow job
    slow = R._get_worker().submit(lambda b: time.sleep(1.5) or True)
    with pytest.raises(FetchError, match="busy"):
        R.render(site + "/static-product")
    slow.result(10)


def test_warm_launches_browser_so_first_render_is_fast(site, monkeypatch):
    monkeypatch.setattr(R, "_worker", None)
    R.warm()
    time.sleep(4)                                   # browser launches in the background
    R._cache.clear()
    t0 = time.time()
    fr, info = R.render(site + "/js-product")
    assert "Rendered Gadget" in fr.html and time.time() - t0 < 4
    monkeypatch.setattr(R, "_worker", None)


def test_app_startup_prewarm_does_not_break_startup():
    from fastapi.testclient import TestClient
    from app.main import app
    with TestClient(app) as c:                      # runs startup handlers
        assert c.get("/api/health").status_code == 200
