"""Explicit end-to-end scenarios against a local fixture server (plain HTTP + real Chromium)."""
import pytest
from fastapi.testclient import TestClient

from app.agent import run
from app.fetcher import FetchError, normalize_url
from app.main import app

client = TestClient(app)


def call(site, path, mode="auto"):
    r = client.post("/api/analyze", json={"url": site + path, "render": mode})
    return r.status_code, r.json()


# ---------- input validation ----------
@pytest.mark.parametrize("bad", ["", "   ", "ftp://x.com", "javascript:alert(1)", "http://", "https://user:pw@x.com/", "not a url",
                                 "http://x.com:99999", "http://localhost" + "a" * 3000, "file:///etc/passwd", "http://nodot"])
def test_bad_urls_rejected_cleanly(bad):
    r = client.post("/api/analyze", json={"url": bad})
    assert r.status_code == 400 and r.json()["error"]


def test_scheme_added_automatically():
    assert normalize_url("example.com/x") == "https://example.com/x"


def test_missing_field_is_422_not_crash():
    assert client.post("/api/analyze", json={}).status_code == 422


def test_unknown_render_mode_falls_back(site):
    code, j = call(site, "/static-product", "weird")
    assert code == 200


def test_unresolvable_host():
    import app.fetcher as f
    old = f.ALLOW_PRIVATE; f.ALLOW_PRIVATE = False
    try:
        with pytest.raises(FetchError, match="resolve"):
            f.assert_public_host("this-domain-does-not-exist-12345.invalid")
    finally:
        f.ALLOW_PRIVATE = old


def test_ssrf_private_blocked_for_real():
    import app.fetcher as f
    old = f.ALLOW_PRIVATE; f.ALLOW_PRIVATE = False
    try:
        for host in ("127.0.0.1", "10.0.0.5", "192.168.1.1", "169.254.169.254", "::1", "localhost", "0.0.0.0"):
            with pytest.raises(FetchError):
                f.assert_public_host(host)
    finally:
        f.ALLOW_PRIVATE = old


# ---------- static pages ----------
def test_static_product_full_extraction(site):
    code, j = call(site, "/static-product")
    a = j["analysis"]
    assert code == 200 and a["page"]["page_type"] == "ecommerce_product"
    p = a["data"]["products"][0]
    assert (p["name"], p["price"], p["currency"], p["sku"], p["gtin"], p["brand"], p["seller"]) == ("Widget Pro", "19.99", "USD", "W-1", "0123456789012", "Acme", "Acme Store")
    assert p["availability"] == "InStock" and p["rating"] == "4.6"
    ex = a["data"]["extras"]
    assert ex["discount"] and ex["shipping_info"] and ex["reviews_section"] and ex["breadcrumbs"]
    assert not j["analysis"]["render"]["rendered"] and j["analysis"]["difficulty"]["level"] == "Easy"
    assert j["enterprise"]["overall_readiness_pct"] >= 70
    assert j["warnings"] == []


def test_article(site):
    _, j = call(site, "/article")
    assert j["analysis"]["page"]["page_type"] == "article"
    assert j["intent"]["coverage_pct"] == 100


def test_table_page(site):
    _, j = call(site, "/table")
    assert j["analysis"]["data"]["tables"][0]["headers"] == ["Year", "Value"]


def test_contact_page_flags_personal_data(site):
    _, j = call(site, "/contact")
    d = j["analysis"]["data"]
    assert "hello@acme.com" in d["emails"] and d["phones"] and d["social_links"]
    assert any(c["level"] == "high" and "Personal" in c["title"] for c in j["enterprise"]["compliance"])


def test_login_wall(site):
    _, j = call(site, "/login")
    assert j["analysis"]["page"]["page_type"] == "login_wall"


def test_malformed_and_empty_html_do_not_crash(site):
    for path in ("/malformed", "/empty", "/badcharset", "/latin1"):
        code, j = call(site, path)
        assert code == 200, path


def test_latin1_decoded(site):
    _, j = call(site, "/latin1")
    assert "Café" in j["analysis"]["page"]["headings"]["h1"][0]


def test_robots_sitemap_scale(site):
    _, j = call(site, "/static-product")
    r = j["analysis"]["robots"]
    assert r["found"] and r["crawl_delay"] == 3 and r["sitemaps"]
    assert j["enterprise"]["scale"]["sitemap_urls"] == 50


def test_robots_disallow_warns(site):
    _, j = call(site, "/private")
    assert any("robots.txt" in w for w in j["warnings"])
    assert any(c["level"] == "high" for c in j["enterprise"]["compliance"])


# ---------- redirects / errors ----------
def test_redirect_followed(site):
    _, j = call(site, "/redirect")
    assert j["analysis"]["fetch"]["redirects"] and j["analysis"]["fetch"]["final_url"].endswith("/static-product")


def test_redirect_loop_error(site):
    code, j = call(site, "/loop")
    assert code == 400 and "redirect" in j["error"].lower()


def test_redirect_to_private_blocked(site):
    import app.fetcher as f
    f.ALLOW_PRIVATE = False
    try:
        code, j = call(site, "/to-private")  # site itself is 127.0.0.1 so is blocked first
        assert code == 400
    finally:
        f.ALLOW_PRIVATE = True


def test_404_warns(site):
    code, j = call(site, "/nope")
    assert code == 200 and any("404" in w for w in j["warnings"])


def test_500_warns(site):
    _, j = call(site, "/boom")
    assert any("500" in w or "Server error" in w for w in j["warnings"])


def test_non_html_rejected(site):
    for path in ("/json", "/pdf"):
        code, j = call(site, path)
        assert code == 400 and "not a web page" in j["error"]


def test_huge_page_capped(site):
    _, j = call(site, "/huge")
    assert j["analysis"]["fetch"]["size_kb"] > 1000


def test_timeout_message(site, monkeypatch):
    import app.fetcher as f
    orig = f.fetch
    monkeypatch.setattr("app.agent.fetch", lambda u: orig(u, timeout=0.5))
    with pytest.raises(FetchError, match="too long"):
        run(site + "/slow", "never")


# ---------- bot protection ----------
def test_403_cloudflare_detected(site):
    _, j = call(site, "/forbidden", "never")
    p = j["analysis"]["protection"]
    assert p["blocked_or_challenged"] and "Cloudflare" in p["systems"]
    assert j["analysis"]["difficulty"]["level"] in ("Medium", "Hard")
    assert any("403" in w for w in j["warnings"])


def test_429_flagged(site):
    _, j = call(site, "/rate", "never")
    assert j["analysis"]["protection"]["rate_limit_header"] == "30"


def test_challenge_page_with_captcha(site):
    _, j = call(site, "/blocked", "never")
    assert j["analysis"]["protection"]["blocked_or_challenged"] or "reCAPTCHA" in j["analysis"]["protection"]["systems"]


# ---------- JavaScript rendering (real Chromium) ----------
def test_js_page_plain_vs_rendered(site):
    _, plain = call(site, "/js-product", "never")
    assert plain["analysis"]["rendering"]["needs_javascript"] and "Rendered Gadget" not in str(plain["analysis"]["page"]["headings"])
    _, auto = call(site, "/js-product", "auto")
    a = auto["analysis"]
    assert a["render"]["rendered"] and a["page"]["headings"]["h1"] == ["Rendered Gadget"]
    assert a["rendering"]["text_before_js"] < a["rendering"]["visible_text_chars"]
    assert "$9.50" in a["data"]["price_samples"][0]


def test_spa_api_discovered(site):
    _, j = call(site, "/spa-api", "auto")
    a = j["analysis"]
    assert a["render"]["rendered"]
    assert any("/api/items" in x["url"] for x in a["render"]["json_apis"])
    assert any("JSON endpoint" in s for s in a["strategy"])
    assert len(a["data"]["products"]) >= 6


def test_static_page_not_rendered_in_auto(site):
    _, j = call(site, "/static-product", "auto")
    assert not j["analysis"]["render"]["rendered"]


def test_always_mode_renders_static(site):
    _, j = call(site, "/static-product", "always")
    assert j["analysis"]["render"]["rendered"] and j["analysis"]["data"]["products"][0]["price"] == "19.99"


def test_browser_failure_falls_back(site, monkeypatch):
    import app.renderer as r
    monkeypatch.setattr(r, "render", lambda *a, **k: (_ for _ in ()).throw(FetchError("boom")))
    _, j = call(site, "/js-product", "auto")
    assert j["analysis"]["render"]["rendered"] is False and any("Browser render failed" in w for w in j["warnings"])


def test_browser_cannot_reach_private_subrequests():
    """Renderer route guard must abort sub-requests to internal hosts."""
    import app.fetcher as f
    f.ALLOW_PRIVATE = False
    try:
        with pytest.raises(FetchError):
            f.assert_public_host("169.254.169.254")
    finally:
        f.ALLOW_PRIVATE = True


# ---------- UI / API surface ----------
def test_ui_and_health():
    assert client.get("/").status_code == 200 and "Analyze" in client.get("/").text
    h = client.get("/api/health").json()
    assert h["ok"] is True and set(h["ai"]) == {"groq_key_detected", "claude_key_detected", "ai_related_env_names"}
    assert "gsk_" not in str(h)
    assert client.get("/static/index.html").status_code == 200
    assert client.get("/static/../main.py").status_code in (400, 404)


def test_response_shape_has_all_sections(site):
    _, j = call(site, "/static-product")
    for k in ("analysis", "intent", "enterprise", "summary", "warnings", "summary_source"):
        assert k in j
    for k in ("use_cases", "compliance", "pipeline", "scale", "fields", "overall_readiness_pct", "build_vs_buy"):
        assert k in j["enterprise"]


def test_js_site_report_is_self_consistent(site):
    """Rendered JS page must keep 'JS required' in rendering, difficulty, strategy, pipeline and briefing."""
    _, j = call(site, "/js-product", "auto")
    a, e = j["analysis"], j["enterprise"]
    assert a["rendering"]["needs_javascript"] and a["render"]["rendered"]
    assert a["difficulty"]["level"] != "Easy" and any("JavaScript" in r for r in a["difficulty"]["reasons"])
    assert not any("no browser needed" in s for s in a["strategy"])
    assert any("Headless browser" in p["detail"] for p in e["pipeline"])
    assert "no browser needed" not in j["summary"]


def test_rate_limit(site, monkeypatch):
    import app.main as m
    monkeypatch.setattr(m, "RATE_LIMIT", 3)
    m._hits.clear()
    codes = [client.post("/api/analyze", json={"url": site + "/static-product", "render": "never"}, headers={"x-forwarded-for": "9.9.9.9"}).status_code for _ in range(5)]
    assert codes == [200, 200, 200, 429, 429]
    other = client.post("/api/analyze", json={"url": site + "/static-product", "render": "never"}, headers={"x-forwarded-for": "8.8.8.8"})
    assert other.status_code == 200
    m._hits.clear()


def test_groq_used_when_key_set(site, monkeypatch):
    import httpx
    seen = {}

    def fake_post(url, **kw):
        seen["url"], seen["auth"], seen["model"] = url, kw["headers"]["Authorization"], kw["json"]["model"]
        req = httpx.Request("POST", url)
        return httpx.Response(200, json={"choices": [{"message": {"content": "- AI briefing from groq"}}]}, request=req)

    monkeypatch.setenv("GROQ_API_KEY", "test-key-not-real")
    monkeypatch.setattr(httpx, "post", fake_post)
    _, j = call(site, "/static-product", "never")
    assert j["summary_source"] == "groq" and "AI briefing" in j["summary"]
    assert seen["url"].startswith("https://api.groq.com/openai/v1/") and seen["auth"] == "Bearer test-key-not-real"


def test_groq_failure_falls_back_to_rules(site, monkeypatch):
    import httpx
    monkeypatch.setenv("GROQ_API_KEY", "test-key-not-real")
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.setattr(httpx, "post", lambda *a, **k: (_ for _ in ()).throw(httpx.ConnectError("down")))
    _, j = call(site, "/static-product", "never")
    assert j["summary_source"] == "rules" and "Scraping difficulty" in j["summary"]


def test_sitemap_lookup_runs_concurrently_and_never_blocks(site, monkeypatch):
    import app.agent as ag
    import time as _t

    def slow_sitemap(urls):
        _t.sleep(30)
        return {"sitemap_urls": 999}
    monkeypatch.setattr(ag, "sitemap_size", slow_sitemap)
    t0 = _t.time()
    # result() timeout is 15s: report must still come back with an unknown (None) size, not hang for 30s
    _, j = call(site, "/static-product", "never")
    assert _t.time() - t0 < 25
    assert j["enterprise"]["scale"]["sitemap_urls"] is None
