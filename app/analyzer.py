"""Deep analysis of how a page can be scraped: rendering, protection, structure, data."""
import json
import re
from collections import Counter
from urllib.parse import urljoin, urlparse

from bs4 import BeautifulSoup

from .fetcher import FetchResult

PRICE_RE = re.compile(r"(?:₹|Rs\.?|INR|\$|€|£|USD|EUR)\s?\d[\d,]*(?:\.\d{1,2})?")
EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
PHONE_RE = re.compile(r"(?<!\d)(?:\+?\d{1,3}[\s-]?)?(?:\(?\d{3,5}\)?[\s-]?)\d{3,4}[\s-]?\d{3,4}(?!\d)")

FRAMEWORKS = {
    "Next.js": ["__NEXT_DATA__", "/_next/"], "Nuxt": ["__NUXT__", "/_nuxt/"],
    "React": ["data-reactroot", "react-dom", "id=\"root\""], "Vue": ["data-v-", "vue.js", "id=\"app\""],
    "Angular": ["ng-version", "ng-app"], "Svelte": ["svelte-"], "WordPress": ["wp-content", "wp-json"],
    "Shopify": ["cdn.shopify.com", "Shopify.theme"], "WooCommerce": ["woocommerce"],
    "Magento": ["Magento_", "mage/"], "jQuery": ["jquery"],
}
PROTECTION = {
    "Cloudflare": ["cf-ray", "cloudflare"], "Akamai": ["akamai", "ak_bmsc"],
    "DataDome": ["datadome"], "PerimeterX/HUMAN": ["_px", "perimeterx"],
    "Imperva": ["incap_ses", "imperva"], "reCAPTCHA": ["g-recaptcha", "recaptcha"],
    "hCaptcha": ["hcaptcha"], "Sucuri": ["sucuri"],
}


def _json_ld(soup):
    items = []
    for s in soup.find_all("script", type="application/ld+json"):
        try:
            data = json.loads(s.string or "")
        except (ValueError, TypeError):
            continue
        stack = data if isinstance(data, list) else [data]
        while stack:
            d = stack.pop()
            if isinstance(d, dict):
                if "@graph" in d:
                    stack.extend(d["@graph"])
                items.append(d)
    return items


def _types(item):
    t = item.get("@type", [])
    return [t] if isinstance(t, str) else list(t)


def _page_facts(tree) -> dict:
    """Everything that needs the *intact* tree (scripts, noscript, empty app roots, captcha widgets, raw text).
    Gathered once so the HTML is parsed a single time; the tree is then stripped for text/structure analysis."""
    scripts = tree.find_all("script")
    noscript = tree.find("noscript")
    machinery = [t.get("src", "") + " " + t.get("href", "") for t in tree.find_all(["script", "iframe", "link"])]
    machinery += [" ".join(t.get("class", [])) for t in tree.select("[class*=captcha], [class*=recaptcha]")]
    machinery += [t.get("src", "") for t in tree.find_all("iframe")]
    return {
        "scripts": len(scripts), "ext": sum(1 for x in scripts if x.get("src")),
        "inline_bytes": sum(len(x.string or "") for x in scripts if not x.get("src") and x.get("type") != "application/ld+json"),
        "noscript": noscript.get_text(" ", strip=True) if noscript else None,
        "spa_empty": bool(tree.select_one("#root:empty, #app:empty, #__next:empty")),
        "spa_root": tree.select_one("#root, #app, #__next") is not None,
        "machinery": " ".join(machinery).lower(),
        "vis_low": tree.get_text(" ", strip=True).lower(),
    }


def _detect_rendering(facts, html, text_len):
    low = html.lower()
    techs = [n for n, keys in FRAMEWORKS.items() if any(k.lower() in low for k in keys)]
    spa_shell = facts["spa_empty"] or (facts["spa_root"] and text_len < 400)
    inline_bytes, n_scripts, ext = facts["inline_bytes"], facts["scripts"], facts["ext"]
    nos = (facts["noscript"] or "").lower()
    nos_js = text_len < 1500 and "javascript" in nos and any(w in nos for w in ("enable", "disabled", "not available", "required", "turn on"))
    needs_js = spa_shell or nos_js or text_len < 25 or (text_len < 400 and (n_scripts > 5 or inline_bytes > 1500)) or \
        (text_len < 400 and bool(ext) and "document.write" not in low and n_scripts >= 3 and inline_bytes > 300)
    return {
        "type": "client-rendered (JavaScript required)" if needs_js else "server-rendered (plain HTML)",
        "needs_javascript": needs_js,
        "script_tags": n_scripts, "external_scripts": ext, "visible_text_chars": text_len,
        "technologies": techs, "has_embedded_state": "__NEXT_DATA__" in html or "__NUXT__" in html
        or "window.__INITIAL_STATE__" in html,
        "noscript_hint": (facts["noscript"][:140] if facts["noscript"] is not None else None),
    }


def _detect_protection(fr: FetchResult, facts: dict):
    skip = {"content-security-policy", "content-security-policy-report-only", "permissions-policy", "link", "report-to", "nel", "feature-policy"}
    hdr = " ".join(f"{k}:{v}" for k, v in fr.headers.items() if k.lower() not in skip).lower()
    # only look at machinery (script/iframe/link sources, widget classes) - never visible article text
    machinery = facts["machinery"]
    machinery = machinery.replace("cdnjs.cloudflare.com", "")  # public JS CDN, not a bot wall
    found = [n for n, keys in PROTECTION.items() if any(k in hdr or k in machinery for k in keys)]
    vis_low = facts["vis_low"]
    vis_len = len(vis_low)
    cdn = []
    blocked = fr.status in (401, 403, 429, 503) or (vis_len < 1500 and any(
        w in vis_low for w in ("verify you are human", "access denied", "captcha", "unusual traffic", "just a moment")))
    challenged = bool(blocked and (fr.status >= 400 or found))
    captcha = [f for f in found if "captcha" in f.lower()]
    if not challenged:  # vendor present but we were not blocked: CDN / form captcha only
        cdn, found = [f for f in found if f not in captcha], []
    return {"status": fr.status, "blocked_or_challenged": challenged, "cdn": cdn, "captcha_widgets": captcha,
            "systems": found, "rate_limit_header": fr.headers.get("retry-after")}


def _classify(soup, jsonld, text, url, techs=()):
    types = {t.lower() for i in jsonld for t in _types(i)}
    path = urlparse(url).path.lower().rstrip("/")
    og_tag = soup.find("meta", property="og:type")
    og = (og_tag.get("content") or "").lower() if og_tag else ""
    low = text.lower()
    s = Counter()
    # strong, explicit signals
    if types & {"product", "productgroup"}: s["ecommerce_product"] += 7
    if types & {"itemlist", "collectionpage", "offercatalog"}: s["ecommerce_listing"] += 1
    if types & {"article", "newsarticle", "blogposting", "report", "scholarlyarticle"}: s["article"] += 7
    if types & {"jobposting"}: s["job"] += 7
    if types & {"recipe"}: s["recipe"] += 7
    if types & {"event"}: s["event"] += 7
    if types & {"localbusiness", "restaurant", "corporation"}: s["business"] += 3
    if og == "product": s["ecommerce_product"] += 5
    if og == "article": s["article"] += 5
    # commerce signals
    prices = len(PRICE_RE.findall(text))
    cards = len(soup.select("[class*=product_pod], [class*=product-card], [class*=productCard], [class*=product-item], [class*=product-tile], li[class*=product], [data-product-id], [data-sku]"))
    buy = bool(soup.select("[class*=add-to-cart], [class*=add_to_cart], [class*=addtocart], [class*=basket], button[name=add], [class*=buy-now], [id*=add-to-cart], [class*=product_main], [class*=product-detail], [class*=product_page], [class*=product-page], [itemprop=price]")) or \
        bool(re.search(r"\badd to (cart|bag|basket)\b|\bbuy now\b|\b(in|out of) stock\b|\bsold out\b|\bonly \d+ left\b", low))
    ecom_tech = any(t in techs for t in ("Shopify", "WooCommerce", "Magento"))
    if cards >= 4: s["ecommerce_listing"] += 5
    elif prices >= 6 and buy: s["ecommerce_listing"] += 4
    if prices >= 1 and buy and cards < 4 and soup.find("h1"): s["ecommerce_product"] += 4
    if ecom_tech: s["ecommerce_listing"] += 2
    if re.search(r"/(products?|p|item|dp|pd)/", path + "/"): s["ecommerce_product"] += 2
    if re.search(r"/(collections?|category|categories|shop|c|catalogue|search)(/|$)", path): s["ecommerce_listing"] += 2
    # content signals
    if soup.find("article"): s["article"] += 1
    if re.search(r"/(blog|news|post|posts|article|story|stories)(/|$)", path) or re.search(r"/\d{4}/\d{2}/", path): s["article"] += 2
    if re.search(r"/(jobs?|careers?|vacanc)", path): s["job"] += 3
    if re.search(r"/(about|contact|company|team)(-us)?$", path): s["business"] += 3
    elif re.search(r"(about us|contact us|our team|get in touch)", low) and len(text) < 3500: s["business"] += 1
    ths = len(soup.select("table th")); rows = len(soup.select("table tr"))
    if ths >= 2 and rows >= 4: s["data_table"] += (1 if (buy or prices) else 4)  # spec tables on shop pages are not datasets
    if soup.find("form") and soup.find("input", {"type": "password"}) and len(text) < 1200: s["login_wall"] += 5
    if not s: return "general_website", 0.3
    best, score = s.most_common(1)[0]
    if score < 3: return "general_website", 0.3
    return best, round(min(0.95, 0.4 + score / 14), 2)


def _products(soup, jsonld):
    out = []
    for i in jsonld:
        if "product" in {t.lower() for t in _types(i)}:
            o = i.get("offers") or {}
            o = o[0] if isinstance(o, list) and o else o if isinstance(o, dict) else {}
            r = i.get("aggregateRating") or {}
            out.append({"name": i.get("name"), "price": o.get("price") or o.get("lowPrice"),
                        "currency": o.get("priceCurrency"), "availability": str(o.get("availability", "")).split("/")[-1] or None,
                        "rating": r.get("ratingValue"), "reviews": r.get("reviewCount") or r.get("ratingCount"),
                        "sku": i.get("sku"), "gtin": i.get("gtin") or i.get("gtin13") or i.get("gtin12") or i.get("gtin8"),
                        "mpn": i.get("mpn"), "description": (i.get("description") or "")[:160] or None,
                        "image": i.get("image") if isinstance(i.get("image"), str) else (i.get("image") or [None])[0] if isinstance(i.get("image"), list) else None,
                        "seller": ((o.get("seller") or {}).get("name") if isinstance(o.get("seller"), dict) else None),
                        "brand": (i.get("brand") or {}).get("name") if isinstance(i.get("brand"), dict) else i.get("brand"),
                        "source": "json-ld"})
    if not out:
        for el in soup.select("[class*=product-card], [class*=product-item], [class*=product_pod], li[class*=product], div[class*=product]")[:30]:
            t = el.get_text(" ", strip=True)
            pm = PRICE_RE.search(t)
            h = el.find(["h1", "h2", "h3", "h4", "a"])
            if pm and h:
                out.append({"name": h.get("title") or h.get_text(strip=True)[:120], "price": pm.group(0),
                            "source": "html-heuristic"})
    return out[:25]


def _selector_candidates(soup):
    cands = []
    for label, sels in {
        "title": ["h1", "[itemprop=name]", "meta[property='og:title']"],
        "price": ["[itemprop=price]", "[class*=price]", ".price_color"],
        "items": ["[class*=product]", "article", "li[class*=item]", "tr"],
        "next_page": ["a[rel=next]", "li.next a", "[class*=pagination] a", "a[class*=next]"],
    }.items():
        for sel in sels:
            n = len(soup.select(sel))
            if n:
                cands.append({"field": label, "selector": sel, "matches": n}); break
    return cands


def analyze(fr: FetchResult, js_hint: bool = False) -> dict:
    """js_hint: the plain-HTTP pass proved this site needs JavaScript (we are now analysing browser-rendered HTML)."""
    soup = BeautifulSoup(fr.html, "lxml")          # the ONLY parse (was 4: free-tier CPU is ~10x slower than a laptop)
    jsonld = _json_ld(soup)
    facts = _page_facts(soup)
    for t in soup(["script", "style", "noscript", "template"]):
        t.decompose()
    text = soup.get_text(" ", strip=True)
    full = soup
    base = fr.final_url
    host = urlparse(base).netloc

    meta = {}
    for m in full.find_all("meta"):
        k = m.get("property") or m.get("name")
        if k and m.get("content") and (k.startswith("og:") or k in ("description", "keywords", "author", "robots", "twitter:title")):
            meta[k] = m["content"][:300]

    links = [urljoin(base, a["href"]) for a in soup.find_all("a", href=True) if not a["href"].startswith(("#", "javascript:", "mailto:", "tel:"))]
    internal = sorted({l for l in links if urlparse(l).netloc == host})
    external = sorted({l for l in links if urlparse(l).netloc != host})
    socials = sorted({l for l in external if any(s in l for s in ("facebook.com", "twitter.com", "x.com", "linkedin.com", "instagram.com", "youtube.com", "github.com"))})
    imgs = [urljoin(base, i.get("src") or i.get("data-src")) for i in soup.find_all("img") if i.get("src") or i.get("data-src")]
    tables = [{"rows": len(t.find_all("tr")), "headers": [h.get_text(strip=True) for h in t.find_all("th")][:8]} for t in soup.find_all("table")][:5]
    forms = [{"action": f.get("action"), "method": (f.get("method") or "get").lower(),
              "inputs": [i.get("name") for i in f.find_all(["input", "select", "textarea"]) if i.get("name")][:8]} for f in soup.find_all("form")][:5]
    pagination = bool(soup.select("a[rel=next], li.next, [class*=pagination], [class*=pager]")) or \
        bool(re.search(r"[?&](page|p)=\d+", " ".join(internal[:200])))
    emails = sorted(set(EMAIL_RE.findall(text + " " + " ".join(a["href"] for a in full.select("a[href^=mailto]")))))[:10]
    phones = sorted({p.strip() for p in PHONE_RE.findall(text) if len(re.sub(r"\D", "", p)) >= 9})[:10]
    prices = PRICE_RE.findall(text)
    headings = {f"h{i}": [h.get_text(" ", strip=True)[:120] for h in soup.find_all(f"h{i}")][:8] for i in (1, 2, 3)}
    rendering = _detect_rendering(facts, fr.html, len(text))
    if js_hint:
        rendering["needs_javascript"] = True
        rendering["type"] = "client-rendered (JavaScript required)"
    ptype, conf = _classify(full, jsonld, text, base, rendering["technologies"])
    products = _products(full, jsonld)
    if ptype == "general_website" and len(products) >= 3:
        ptype, conf = "ecommerce_listing", 0.6
    protection = _detect_protection(fr, facts)

    low_text = text.lower()
    crumbs = []
    for i in jsonld:
        if "breadcrumblist" in {t.lower() for t in _types(i)}:
            crumbs = [(e.get("name") or (e.get("item") or {}).get("name") if isinstance(e.get("item"), dict) else e.get("name")) for e in i.get("itemListElement", []) if isinstance(e, dict)]
    if not crumbs:
        bc = full.select_one("[class*=breadcrumb], nav[aria-label*=readcrumb]")
        crumbs = [x.get_text(strip=True) for x in bc.find_all(["a", "li"])][:8] if bc else []
    extras = {
        "breadcrumbs": [c for c in crumbs if c][:8],
        "discount": bool(re.search(r"\d{1,2}\s?%\s?off|save\s+\d|was\s*[\$₹£€]|mrp|strike", low_text)) or bool(full.select("del, s, [class*=old-price], [class*=was-price], [class*=strike]")),
        "variants": bool(full.select("select[name*=size], select[name*=color], [class*=swatch], [class*=variant], [class*=size-selector]")),
        "shipping_info": bool(re.search(r"free (shipping|delivery)|delivery by|ships (in|within)|shipping", low_text)),
        "seller_info": bool(re.search(r"sold by|seller|fulfilled by|ships from", low_text)),
        "reviews_section": bool(full.select("[class*=review], [itemprop=review], [class*=rating]")),
        "description": bool(full.select("[itemprop=description], [class*=description], #description, meta[name=description]")),
        "canonical": bool(full.select_one("link[rel=canonical]")),
        "hreflang": len(full.select("link[rel=alternate][hreflang]")),
        "images_alt_ratio": round(sum(1 for i in soup.find_all("img") if i.get("alt")) / max(1, len(soup.find_all("img"))), 2),
        "lazy_images": bool(full.select("img[data-src], img[loading=lazy]")),
        "infinite_scroll_hint": bool(re.search(r"infinite|load[- ]more|show[- ]more", fr.html.lower())),
        "api_hints": sorted(set(re.findall(r"""["'](/(?:api|graphql|wp-json|_next/data)[^"'\s]{0,60})""", fr.html)))[:6],
        "personal_data": bool(emails or phones),
    }

    # difficulty score 0-100
    diff, reasons = 10, []
    if rendering["needs_javascript"]: diff += 35; reasons.append("Content is built by JavaScript - needs a headless browser or the site's hidden API")
    if protection["systems"]: diff += 25; reasons.append("Bot protection detected: " + ", ".join(protection["systems"]))
    if protection["blocked_or_challenged"]: diff += 20; reasons.append("Site returned a block/challenge to a plain request")
    if not fr.robots.get("allowed", True): diff += 10; reasons.append("robots.txt disallows this path for bots")
    if ptype == "login_wall": diff += 15; reasons.append("Login wall - data is behind authentication")
    if jsonld: diff -= 5; reasons.append("Clean structured data (JSON-LD) available - easiest extraction route")
    diff = max(0, min(100, diff))
    level = "Easy" if diff < 25 else "Medium" if diff < 55 else "Hard"

    strategy = []
    if jsonld: strategy.append("Parse JSON-LD <script> blocks - most stable, survives redesigns")
    if rendering["has_embedded_state"]: strategy.append("Read the embedded app state JSON (__NEXT_DATA__ / __NUXT__) instead of rendering")
    if rendering["needs_javascript"]: strategy.append("Open DevTools > Network > XHR/Fetch and call the JSON API directly; else use Playwright")
    else: strategy.append("Plain HTTP GET + CSS selectors (BeautifulSoup/lxml) is sufficient - no browser needed")
    if pagination: strategy.append("Follow pagination links (rel=next / ?page=N) with a polite delay")
    if fr.robots.get("sitemaps"): strategy.append("Use the sitemap(s) to enumerate URLs instead of crawling")
    if protection["systems"] or protection["blocked_or_challenged"]: strategy.append("Rotate realistic headers, slow request rate, consider official API/partner feed")
    strategy.append(f"Respect robots.txt{' (crawl-delay %s s)' % fr.robots['crawl_delay'] if fr.robots.get('crawl_delay') else ''} and the site's terms of service")

    return {
        "page": {"title": (full.title.string.strip() if full.title and full.title.string else None),
                 "language": (full.html or {}).get("lang") if full.html else None,
                 "meta": meta, "page_type": ptype, "page_type_confidence": conf, "headings": headings},
        "fetch": {"final_url": fr.final_url, "status": fr.status, "elapsed_ms": fr.elapsed_ms,
                  "size_kb": round(fr.size_bytes / 1024, 1), "redirects": fr.redirects,
                  "content_type": fr.headers.get("content-type"), "server": fr.headers.get("server")},
        "robots": fr.robots, "rendering": rendering, "protection": protection,
        "difficulty": {"score": diff, "level": level, "reasons": reasons},
        "strategy": strategy, "selectors": _selector_candidates(full),
        "data": {"structured_data_types": sorted({t for i in jsonld for t in _types(i)}), "products": products,
                 "prices_found": len(prices), "price_samples": prices[:8], "emails": emails, "phones": phones,
                 "tables": tables, "forms": forms, "has_pagination": pagination, "images": len(imgs),
                 "image_samples": imgs[:5], "extras": extras, "links_internal": len(internal), "links_external": len(external),
                 "internal_samples": internal[:10], "social_links": socials[:8], "text_chars": len(text),
                 "text_preview": text[:500]},
    }
