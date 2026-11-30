"""Safe page fetching: SSRF guard, robots.txt check, timing/headers capture."""
import ipaddress
import os
import socket
import time
from dataclasses import dataclass, field
from urllib.parse import urlparse, urljoin
from urllib.robotparser import RobotFileParser

import httpx

UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/124.0 Safari/537.36 ScrapeMindBot/1.0")  # what a typical customer scraper would send
ALLOW_PRIVATE = os.getenv("SCRAPEMIND_ALLOW_PRIVATE") == "1"  # tests only
MAX_BYTES = 3_000_000


class FetchError(Exception):
    pass


@dataclass
class FetchResult:
    url: str
    final_url: str
    status: int
    headers: dict
    html: str
    elapsed_ms: int
    size_bytes: int
    redirects: list = field(default_factory=list)
    robots: dict = field(default_factory=dict)


def normalize_url(raw: str) -> str:
    raw = (raw or "").strip()
    if not raw:
        raise FetchError("Please enter a website URL.")
    if "://" not in raw:
        raw = "https://" + raw
    if len(raw) > 2048 or any(c in raw for c in " \t\r\n"):
        raise FetchError("That does not look like a valid URL.")
    try:
        p = urlparse(raw)
        p.port  # raises ValueError on a bad port
    except ValueError:
        raise FetchError("That does not look like a valid URL.")
    if p.scheme not in ("http", "https") or not p.hostname or "." not in p.hostname and p.hostname != "localhost":
        raise FetchError("Only valid http/https URLs are supported.")
    if p.username or p.password:
        raise FetchError("URLs with embedded credentials are not allowed.")
    return raw


def assert_public_host(host: str) -> None:
    """Block loopback/private/link-local targets (SSRF protection)."""
    if ALLOW_PRIVATE:
        return
    try:
        infos = socket.getaddrinfo(host, None)
    except socket.gaierror:
        raise FetchError(f"Could not resolve host '{host}'.")
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if not ip.is_global:
            raise FetchError("That address points to a private/internal network and is blocked.")


def check_robots(client: httpx.Client, url: str) -> dict:  # short timeout: robots must never stall the analysis
    p = urlparse(url)
    robots_url = f"{p.scheme}://{p.netloc}/robots.txt"
    info = {"url": robots_url, "found": False, "allowed": True, "crawl_delay": None, "sitemaps": []}
    try:
        r = client.get(robots_url, timeout=5.0)
        if r.status_code == 200 and "html" not in r.headers.get("content-type", "").lower():
            rp = RobotFileParser()
            rp.parse(r.text.splitlines())
            info["found"] = True
            info["allowed"] = rp.can_fetch(UA, url) and rp.can_fetch("*", url)
            info["crawl_delay"] = rp.crawl_delay("*")
            info["sitemaps"] = rp.site_maps() or []
    except httpx.HTTPError:
        pass
    return info


def fetch(raw_url: str, timeout: float = 12.0) -> FetchResult:
    url = normalize_url(raw_url)
    host = urlparse(url).hostname
    assert_public_host(host)
    headers = {"User-Agent": UA, "Accept": "text/html,application/xhtml+xml,*/*;q=0.8",
               "Accept-Language": "en-US,en;q=0.9"}
    with httpx.Client(headers=headers, timeout=timeout, follow_redirects=False) as client:
        robots = check_robots(client, url)
        redirects, current, start = [], url, time.perf_counter()
        for _ in range(6):
            assert_public_host(urlparse(current).hostname)
            try:
                r = client.get(current)
            except httpx.TimeoutException:
                raise FetchError("The site took too long to respond (timeout).")
            except httpx.HTTPError as e:
                raise FetchError(f"Could not connect to the site ({e.__class__.__name__}).")
            if r.is_redirect and r.headers.get("location"):
                nxt = urljoin(current, r.headers["location"])
                redirects.append({"from": current, "to": nxt, "status": r.status_code})
                current = nxt
                continue
            break
        else:
            raise FetchError("Too many redirects.")
        elapsed = int((time.perf_counter() - start) * 1000)
        body = r.content[:MAX_BYTES]
        ctype = r.headers.get("content-type", "").lower()
        if ctype and not any(t in ctype for t in ("html", "xml", "text/plain")):
            raise FetchError(f"This URL returns '{ctype.split(';')[0]}', not a web page (HTML). Paste a page link instead.")
        try:
            html = body.decode(r.encoding or "utf-8", errors="replace")
        except LookupError:
            html = body.decode("utf-8", errors="replace")
        return FetchResult(url=url, final_url=current, status=r.status_code, headers=dict(r.headers),
                           html=html, elapsed_ms=elapsed, size_bytes=len(r.content),
                           redirects=redirects, robots=robots)


def sitemap_size(sitemaps: list, limit: int = 2) -> dict:
    """Estimate site scale from sitemap(s): URL count (one nested level, capped fetches)."""
    import re
    total, sub, fetched = 0, [], 0
    with httpx.Client(headers={"User-Agent": UA}, timeout=10, follow_redirects=False) as c:
        queue = list(sitemaps)[:limit]
        while queue and fetched < 4:
            u = queue.pop(0)
            try:
                assert_public_host(urlparse(u).hostname)
                r = c.get(u)
            except (httpx.HTTPError, FetchError):
                continue
            fetched += 1
            locs = re.findall(r"<loc>\s*([^<\s]+)\s*</loc>", r.text[:2_000_000])
            if "<sitemapindex" in r.text[:2000]:
                sub += locs
                queue += locs[:2]
            else:
                total += len(locs)
    est = total if total else None
    return {"sitemap_urls": est, "child_sitemaps": len(sub), "checked": fetched, "estimated": bool(sub)}
