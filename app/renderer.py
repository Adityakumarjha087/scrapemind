"""Headless-browser rendering (Playwright) for JavaScript-built pages."""
import time
from urllib.parse import urlparse

from .fetcher import FetchError, FetchResult, UA, assert_public_host, normalize_url

import os
import threading

BLOCK_TYPES = {"image", "media", "font"}
_SLOTS = threading.BoundedSemaphore(int(os.getenv("SCRAPEMIND_MAX_BROWSERS", "1")))


def render(raw_url: str, base: FetchResult | None = None, timeout_ms: int = 20000) -> tuple[FetchResult, dict]:
    from playwright.sync_api import Error as PWError, sync_playwright

    url = normalize_url(raw_url)
    assert_public_host(urlparse(url).hostname)
    apis: list[dict] = []
    seen_hosts: dict[str, bool] = {}

    def guard(route):
        req = route.request
        host = urlparse(req.url).hostname or ""
        if req.url.startswith(("data:", "blob:")):
            return route.continue_()
        ok = seen_hosts.get(host)
        if ok is None:
            try:
                assert_public_host(host); ok = True
            except FetchError:
                ok = False
            seen_hosts[host] = ok
        if not ok or req.resource_type in BLOCK_TYPES:
            return route.abort()
        route.continue_()

    def on_response(resp):
        try:
            ct = resp.headers.get("content-type", "")
            if resp.request.resource_type in ("xhr", "fetch") and "json" in ct and len(apis) < 12:
                apis.append({"url": resp.url[:200], "status": resp.status, "method": resp.request.method})
        except Exception:
            pass

    start = time.perf_counter()
    if not _SLOTS.acquire(timeout=30):
        raise FetchError("The server is busy rendering other pages. Please retry in a moment.")
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True, args=["--no-sandbox", "--disable-dev-shm-usage", "--disable-gpu"])
            ctx = browser.new_context(user_agent=UA.replace("ScrapeMindBot/1.0", "Mozilla/5.0 ScrapeMindBot/1.0"),
                                      viewport={"width": 1366, "height": 900}, locale="en-US")
            page = ctx.new_page()
            page.route("**/*", guard)
            page.on("response", on_response)
            resp = page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
            try:
                page.wait_for_load_state("networkidle", timeout=8000)
            except PWError:
                pass
            for _ in range(3):  # trigger lazy-loaded content
                page.mouse.wheel(0, 1800)
                page.wait_for_timeout(400)
            html = page.content()
            final, status = page.url, (resp.status if resp else 200)
            headers = dict(resp.headers) if resp else {}
            browser.close()
    except PWError as e:
        raise FetchError(f"Browser rendering failed: {str(e).splitlines()[0][:200]}")
    finally:
        _SLOTS.release()
    elapsed = int((time.perf_counter() - start) * 1000)
    fr = FetchResult(url=url, final_url=final, status=status, headers=headers, html=html,
                     elapsed_ms=elapsed, size_bytes=len(html.encode()),
                     redirects=base.redirects if base else [], robots=base.robots if base else {})
    return fr, {"rendered": True, "render_ms": elapsed, "json_apis": apis}
