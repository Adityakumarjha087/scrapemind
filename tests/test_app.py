import pytest
from fastapi.testclient import TestClient

from app.analyzer import analyze
from app.fetcher import FetchError, FetchResult, assert_public_host, normalize_url
from app.intent import infer_intent
from app.main import app

@pytest.fixture(autouse=True)
def strict_ssrf(monkeypatch):
    import app.fetcher as f
    monkeypatch.setattr(f, "ALLOW_PRIVATE", False)


PRODUCT = """<html lang="en"><head><title>Shoe</title>
<script type="application/ld+json">{"@type":"Product","name":"Runner","brand":{"name":"Acme"},
"offers":{"price":"49.99","priceCurrency":"USD","availability":"https://schema.org/InStock"},
"aggregateRating":{"ratingValue":4.5,"reviewCount":12}}</script></head>
<body><h1>Runner</h1><p>Price $49.99 contact sales@acme.com</p><a href="/p/2">next</a><img src="a.png"></body></html>"""
SPA = "<html><body><div id='root'></div>" + "<script src='a.js'></script>" * 6 + "</body></html>"


def fr(html, status=200, headers=None):
    return FetchResult("https://x.com/product/1", "https://x.com/product/1", status, headers or {}, html, 120, len(html), [], {"allowed": True, "found": True, "sitemaps": []})


def test_product_page():
    a = analyze(fr(PRODUCT))
    assert a["page"]["page_type"] == "ecommerce_product"
    assert a["data"]["products"][0]["price"] == "49.99"
    assert not a["rendering"]["needs_javascript"]
    assert "sales@acme.com" in a["data"]["emails"]
    it = infer_intent(a)
    assert it["coverage_pct"] == 100


def test_spa_detected_hard():
    a = analyze(fr(SPA))
    assert a["rendering"]["needs_javascript"]
    assert a["difficulty"]["score"] >= 40


def test_protection_detected():
    a = analyze(fr("<html>Just a moment</html>", 403, {"cf-ray": "1", "server": "cloudflare"}))
    assert "Cloudflare" in a["protection"]["systems"] and a["protection"]["blocked_or_challenged"]


def test_ssrf_blocked():
    with pytest.raises(FetchError):
        assert_public_host("127.0.0.1")
    with pytest.raises(FetchError):
        normalize_url("ftp://x.com")


def test_api_rejects_private():
    c = TestClient(app)
    r = c.post("/api/analyze", json={"url": "http://localhost:8080"})
    assert r.status_code == 400
    assert c.get("/").status_code == 200


def test_cdn_not_counted_as_protection():
    a = analyze(fr("<html><body><h1>Hi</h1>" + "text " * 100 + "</body></html>", 200, {"server": "cloudflare"}))
    assert a["protection"]["systems"] == [] and a["protection"]["cdn"] == ["Cloudflare"]


def test_single_product_not_listing():
    html = "<html><body><h1>Book</h1><div class='product_main'><p class='price'>£51.77</p><button class='add-to-cart'>Add</button></div></body></html>"
    assert analyze(fr(html))["page"]["page_type"] == "ecommerce_product"


def test_inline_js_rendered_page():
    html = "<html><body><h1>Quotes</h1><div class='quotes'></div><script src='jquery.js'></script><script>var data=" + "[{'a':1}]," * 300 + ";</script></body></html>"
    assert analyze(fr(html))["rendering"]["needs_javascript"]


def test_enterprise_view():
    from app.enterprise import enterprise_view
    a = analyze(fr(PRODUCT))
    e = enterprise_view(a, {"sitemap_urls": 5000}, a["page"]["page_type"])
    names = [u["name"] for u in e["use_cases"]]
    assert "Competitor price intelligence" in names
    price = next(u for u in e["use_cases"] if u["name"] == "Competitor price intelligence")
    assert price["readiness_pct"] >= 80
    assert any(c["title"].startswith("Personal data") for c in e["compliance"])
    assert e["scale"]["sitemap_urls"] == 5000


def test_every_page_type_works():
    from app.enterprise import enterprise_view
    from app.intent import NEEDS, LABELS
    a = analyze(fr("<html><body><h1>Hi</h1>" + "word " * 400 + "</body></html>"))
    for t in LABELS:
        a["page"]["page_type"] = t
        assert "needs" in infer_intent(a)
        assert "use_cases" in enterprise_view(a, {}, t)


def test_wikipedia_style_text_not_flagged_as_protection():
    html = "<html><body><h1>Scraping</h1><p>Vendors like Imperva, hCaptcha and Cloudflare protect sites. " + "word " * 200 + "</p></body></html>"
    assert analyze(fr(html))["protection"]["systems"] == []


def test_noscript_javascript_wall_detected():
    html = "<html><body><noscript>JavaScript is not available. Please enable JavaScript.</noscript><div>" + "x " * 200 + "</div></body></html>"
    assert analyze(fr(html))["rendering"]["needs_javascript"]


def test_csp_header_not_mistaken_for_protection():
    a = analyze(fr("<html><body>" + "word " * 300 + "</body></html>", 200, {"content-security-policy": "script-src https://www.google.com/recaptcha https://cloudflare.com", "server": "nginx"}))
    assert a["protection"]["systems"] == [] and a["protection"]["cdn"] == []


def test_recaptcha_widget_on_normal_page_is_not_a_block():
    a = analyze(fr("<html><body>" + "word " * 300 + "<script src='https://www.google.com/recaptcha/api.js'></script></body></html>"))
    assert not a["protection"]["blocked_or_challenged"] and a["protection"]["systems"] == []


def test_news_homepage_not_product():
    html = "<html><head><meta property='og:type' content='website'></head><body><article><h1>Story</h1>" + "word " * 400 + "</article><p>Subscribe $5 per month</p></body></html>"
    assert analyze(fr(html))["page"]["page_type"] != "ecommerce_product"


def test_og_article_beats_price_mentions():
    html = "<html><head><meta property='og:type' content='article'></head><body><h1>Story</h1>" + "word $5 " * 200 + "</body></html>"
    assert analyze(fr(html))["page"]["page_type"] == "article"


def test_three_plus_html_products_is_listing():
    cards = "".join(f"<div class='product-card'><h3>P{i}</h3><span>$1{i}.00</span></div>" for i in range(5))
    assert analyze(fr("<html><body><h1>Shop</h1>" + cards + "word " * 100 + "</body></html>"))["page"]["page_type"] == "ecommerce_listing"


def test_product_page_with_spec_table_stays_product():
    rows = "".join(f"<tr><th>Spec{i}</th><td>v{i}</td></tr>" for i in range(7))
    html = f"<html><body><h1>A Book</h1><p class='price_color'>£51.77</p><button>Add to basket</button><table>{rows}</table>" + "word " * 100 + "</body></html>"
    assert analyze(fr(html))["page"]["page_type"] == "ecommerce_product"


def test_product_detected_from_stock_text_without_buy_button():
    html = "<html><body><h1>A Book</h1><div class='product_main'><p class='price_color'>£51.77</p><p>In stock (22 available)</p></div>" + "word " * 100 + "</body></html>"
    assert analyze(fr(html))["page"]["page_type"] == "ecommerce_product"
