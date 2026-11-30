"""Headless-browser rendering (Playwright) for JavaScript-built pages - tuned for speed.

Speed levers (each measured against the original launch-per-request version):
  * one long-lived Chromium owned by a single worker thread (sync Playwright is thread-bound);
    a fresh *context* per job keeps cookies/storage isolated; browser closes after IDLE_SECONDS to free RAM
  * block images, media, fonts and known ad/tracker hosts (never needed to read the DOM)
  * adaptive settle: return as soon as the DOM has stopped mutating and the network is quiet,
    instead of always waiting for a fixed 'networkidle' timeout
  * scroll only when the page is taller than the viewport, and stop when height stops growing
  * small TTL cache so repeat analyses of the same URL are instant
"""
import os
import queue
import threading
import time
from concurrent.futures import Future
from urllib.parse import urlparse

from .fetcher import FetchError, FetchResult, UA, assert_public_host, normalize_url

# NOTE: stylesheets are deliberately NOT blocked - sites like Airbnb only lazy-render listings once CSS gives elements real
# layout (measured: blocking CSS cut Airbnb from 17.8k to 3.8k chars of content).
BLOCK_TYPES = {"image", "media", "font", "websocket", "manifest"}
TRACKERS = ("google-analytics", "googletagmanager", "doubleclick", "googlesyndication", "facebook.net", "facebook.com/tr",
            "hotjar", "segment.io", "segment.com", "mixpanel", "amplitude", "fullstory", "clarity.ms", "newrelic", "nr-data",
            "sentry.io", "datadoghq", "optimizely", "criteo", "taboola", "outbrain", "adsystem", "adnxs", "scorecardresearch",
            "quantserve", "intercom", "hubspot", "tiktok", "snapchat", "linkedin.com/px", "bat.bing", "pinterest.com/ct")
IDLE_SECONDS = int(os.getenv("SCRAPEMIND_BROWSER_IDLE", "300"))  # keep warm 5 min; closes after to free RAM
CACHE_TTL = int(os.getenv("SCRAPEMIND_RENDER_CACHE_TTL", "600"))
MAX_WAIT_JOB = 45

# DOM-stability probe: resolves when no mutations for `quiet` ms (or `cap` ms elapsed). Runs in-page, so no polling round-trips.
SETTLE_JS = """([quiet, cap]) => new Promise(resolve => {
  let last = performance.now(), done = false;
  const finish = () => { if (!done) { done = true; obs.disconnect(); resolve(Math.round(performance.now() - start)); } };
  const start = performance.now();
  const obs = new MutationObserver(() => { last = performance.now(); });
  obs.observe(document.documentElement, {childList: true, subtree: true, characterData: true});
  const tick = () => {
    const now = performance.now();
    if (now - last >= quiet || now - start >= cap) return finish();
    setTimeout(tick, 60);
  };
  tick();
})"""

_cache: dict[str, tuple[float, FetchResult, dict]] = {}
_cache_lock = threading.Lock()


def _blocked_host(url: str) -> bool:
    u = url.lower()
    return any(t in u for t in TRACKERS)


class _Worker:
    """Owns Playwright + the browser; all browser work happens on this one thread."""

    def __init__(self):
        self.jobs: "queue.Queue" = queue.Queue()
        self.thread = threading.Thread(target=self._loop, daemon=True, name="playwright-worker")
        self.thread.start()

    def submit(self, fn, *a) -> Future:
        fut: Future = Future()
        self.jobs.put((fut, fn, a))
        return fut

    def _loop(self):
        pw = browser = None
        try:
            while True:
                try:
                    fut, fn, a = self.jobs.get(timeout=IDLE_SECONDS)
                except queue.Empty:  # idle: release ~200MB of RAM, relaunch on demand
                    if browser:
                        try: browser.close()
                        except Exception: pass
                        browser = None
                    if pw:
                        try: pw.stop()
                        except Exception: pass
                        pw = None
                    continue
                if not fut.set_running_or_notify_cancel():
                    continue
                try:
                    from playwright.sync_api import sync_playwright
                    if pw is None:
                        pw = sync_playwright().start()
                    if browser is None or not browser.is_connected():
                        browser = pw.chromium.launch(headless=True, args=[
                            "--no-sandbox", "--disable-dev-shm-usage", "--disable-gpu", "--disable-extensions",
                            "--disable-background-networking", "--disable-sync", "--mute-audio", "--no-first-run",
                            "--disable-component-update", "--disable-default-apps"])
                    fut.set_result(fn(browser, *a))
                except BaseException as e:  # noqa: BLE001 - surfaced to caller
                    if browser is not None and not browser.is_connected():
                        browser = None
                    fut.set_exception(e)
        finally:
            for c in (browser, pw):
                try: c and (c.close() if c is browser else c.stop())
                except Exception: pass


_worker: _Worker | None = None
_worker_lock = threading.Lock()


def _get_worker() -> _Worker:
    global _worker
    with _worker_lock:
        if _worker is None or not _worker.thread.is_alive():
            _worker = _Worker()
        return _worker


def warm() -> None:
    """Launch the worker + Chromium in the background (called at app start) so the first user does not pay the cold start."""
    try:
        _get_worker().submit(lambda browser: True)
    except Exception:
        pass


def _do_render(browser, url: str, timeout_ms: int) -> tuple[dict, dict]:
    from playwright.sync_api import Error as PWError

    apis: list[dict] = []
    host_ok: dict[str, bool] = {}
    stats = {"blocked": 0, "requests": 0}

    def guard(route):
        req = route.request
        stats["requests"] += 1
        if req.url.startswith(("data:", "blob:")):
            return route.continue_()
        if req.resource_type in BLOCK_TYPES or _blocked_host(req.url):
            stats["blocked"] += 1
            return route.abort()
        host = urlparse(req.url).hostname or ""
        ok = host_ok.get(host)
        if ok is None:
            try:
                assert_public_host(host); ok = True
            except FetchError:
                ok = False
            host_ok[host] = ok
        if not ok:
            stats["blocked"] += 1
            return route.abort()
        route.continue_()

    def on_response(resp):
        try:
            ct = resp.headers.get("content-type", "")
            if resp.request.resource_type in ("xhr", "fetch") and "json" in ct and len(apis) < 12:
                apis.append({"url": resp.url[:200], "status": resp.status, "method": resp.request.method})
        except Exception:
            pass

    t0 = time.perf_counter()
    ctx = browser.new_context(user_agent=UA, viewport={"width": 1366, "height": 900}, locale="en-US",
                              java_script_enabled=True, service_workers="block")
    try:
        page = ctx.new_page()
        page.route("**/*", guard)
        page.on("response", on_response)
        resp = page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
        t_dcl = time.perf_counter()
        # adaptive settle, two signals: (1) network idle (capped at 3s - trackers are blocked so it is usually reached fast),
        # then (2) DOM quiet for 350ms. Waiting on the network too stops us returning before hydration fetches finish.
        try:
            page.wait_for_load_state("networkidle", timeout=3000)
        except PWError:
            pass
        settle_ms = page.evaluate(SETTLE_JS, [350, 3000])
        # scroll only if there is more page below; stop when height stops growing
        scrolls = 0
        h = page.evaluate("document.documentElement.scrollHeight")
        while scrolls < 3 and h > 1000:
            page.mouse.wheel(0, 2200)
            page.wait_for_timeout(150)
            nh = page.evaluate("document.documentElement.scrollHeight")
            scrolls += 1
            if nh <= h:
                break
            page.evaluate(SETTLE_JS, [200, 1200])
            h = nh
        html = page.content()
        final, status = page.url, (resp.status if resp else 200)
        headers = dict(resp.headers) if resp else {}
    except PWError as e:
        raise FetchError(f"Browser rendering failed: {str(e).splitlines()[0][:200]}")
    finally:
        try: ctx.close()
        except Exception: pass
    total = int((time.perf_counter() - t0) * 1000)
    return ({"final": final, "status": status, "headers": headers, "html": html},
            {"rendered": True, "render_ms": total, "json_apis": apis,
             "timings": {"load_ms": int((t_dcl - t0) * 1000), "settle_ms": settle_ms, "scrolls": scrolls,
                         "requests": stats["requests"], "blocked": stats["blocked"]}})


def render(raw_url: str, base: FetchResult | None = None, timeout_ms: int = 20000) -> tuple[FetchResult, dict]:
    url = normalize_url(raw_url)
    assert_public_host(urlparse(url).hostname)

    now = time.time()
    with _cache_lock:
        hit = _cache.get(url)
        if hit and now - hit[0] < CACHE_TTL:
            fr0, info0 = hit[1], hit[2]
            fr = FetchResult(**{**fr0.__dict__, "redirects": base.redirects if base else fr0.redirects,
                                "robots": base.robots if base else fr0.robots})
            return fr, {**info0, "cached": True, "render_ms": 0}

    t0 = time.perf_counter()
    fut = _get_worker().submit(_do_render, url, timeout_ms)
    try:
        raw, info = fut.result(timeout=MAX_WAIT_JOB)
    except TimeoutError:
        raise FetchError("The server is busy rendering other pages. Please retry in a moment.")
    except FetchError:
        raise
    except Exception as e:
        raise FetchError(f"Browser rendering failed: {str(e).splitlines()[0][:200]}")
    info["queue_ms"] = max(0, int((time.perf_counter() - t0) * 1000) - info["render_ms"])
    fr = FetchResult(url=url, final_url=raw["final"], status=raw["status"], headers=raw["headers"], html=raw["html"],
                     elapsed_ms=info["render_ms"], size_bytes=len(raw["html"].encode()),
                     redirects=base.redirects if base else [], robots=base.robots if base else {})
    if fr.status < 400:
        with _cache_lock:
            if len(_cache) > 50:
                for k in sorted(_cache, key=lambda k: _cache[k][0])[:25]:
                    _cache.pop(k, None)
            _cache[url] = (time.time(), fr, info)
    return fr, {**info, "cached": False}
