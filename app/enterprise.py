"""Enterprise lens: what MNCs / product companies need from scraping, judged against this site."""

# Business use cases: (name, who, why/KPI, fields needed, refresh cadence)
USE_CASES = {
    "ecommerce": [
        ("Competitor price intelligence", "Retailers, brands, marketplaces (Amazon, Walmart, Flipkart-scale)", "Dynamic repricing, price-match, margin protection", ["name", "price", "currency", "discount", "availability"], "Hourly - daily"),
        ("MAP / pricing-policy monitoring", "Brands & CPG manufacturers (Nike, P&G, Samsung)", "Catch resellers violating minimum advertised price", ["name", "price", "seller", "sku"], "Daily"),
        ("Assortment & catalogue gap analysis", "Category managers, product teams", "Find products/brands competitors list that you don't", ["name", "brand", "category", "sku_gtin"], "Weekly"),
        ("Stock / availability tracking", "Supply-chain, demand planning", "Spot out-of-stock competitors, forecast demand", ["availability", "name", "variants"], "Hourly"),
        ("Review & sentiment mining", "Product & R&D teams, CX", "Feature requests, defect detection, NPS proxy", ["rating", "reviews_count", "reviews_text"], "Weekly"),
        ("Catalogue enrichment & matching", "Marketplaces, aggregators, comparison sites", "Match products across sites by GTIN/SKU, fill missing attributes", ["name", "brand", "sku_gtin", "images", "description"], "Weekly"),
        ("Promotion & discount tracking", "Marketing / pricing analysts", "Know competitor sale depth and timing", ["price", "discount", "shipping"], "Daily"),
    ],
    "article": [
        ("Media & brand monitoring", "PR, comms, hedge funds", "Track mentions and narrative shifts", ["headline", "date", "body", "author"], "Real-time - hourly"),
        ("LLM / NLP training & RAG corpora", "AI labs, product-ML teams", "High-quality text datasets", ["body", "headline", "language"], "Batch"),
        ("Competitive content / SEO research", "Marketing, SEO", "Topic gaps, keyword and backlink targets", ["headline", "body", "internal_links", "meta"], "Weekly"),
    ],
    "job": [
        ("Labour-market & skills intelligence", "HR-tech, consulting, recruiters", "Hiring demand, salary benchmarks, skill trends", ["title", "company", "location", "salary", "skills"], "Daily"),
        ("Competitor hiring signals", "Strategy / investors", "Infer expansion and product bets from roles", ["title", "company", "location", "date"], "Weekly"),
    ],
    "business": [
        ("B2B lead generation", "Sales / SDR teams", "Build ICP lead lists with contacts", ["company", "email", "phone", "social", "description"], "Monthly"),
        ("Competitor & partner intelligence", "Strategy, M&A", "Offerings, clients, positioning", ["description", "social", "services"], "Monthly"),
    ],
    "data_table": [
        ("Alternative data / structured datasets", "Quant funds, analysts, BI teams", "Feed models and dashboards", ["table_rows", "headers"], "Daily - weekly"),
    ],
    "general": [
        ("Site monitoring & change detection", "Compliance, brand protection, SEO", "Detect content, price or policy changes", ["text", "links", "meta"], "Daily"),
        ("Lead & contact discovery", "Sales ops", "Emails, phones, social profiles", ["email", "phone", "social"], "Monthly"),
    ],
}
GROUP = {"ecommerce_product": "ecommerce", "ecommerce_listing": "ecommerce", "article": "article",
         "job": "job", "business": "business", "data_table": "data_table"}


def _field_status(a: dict) -> dict:
    d, ex = a["data"], a["data"]["extras"]
    P = d["products"]
    anyp = lambda k: any(p.get(k) for p in P)
    return {
        "name": bool(P) or bool(a["page"]["headings"]["h1"]),
        "price": d["prices_found"] > 0 or anyp("price"), "currency": anyp("currency") or d["prices_found"] > 0,
        "discount": ex["discount"], "availability": anyp("availability"),
        "brand": anyp("brand"), "sku_gtin": anyp("sku") or anyp("gtin") or anyp("mpn"),
        "category": bool(ex["breadcrumbs"]), "rating": anyp("rating"), "reviews_count": anyp("reviews"),
        "reviews_text": ex["reviews_section"], "images": d["images"] > 0, "description": ex["description"] or anyp("description"),
        "variants": ex["variants"], "shipping": ex["shipping_info"], "seller": ex["seller_info"] or anyp("seller"),
        "headline": bool(a["page"]["headings"]["h1"]), "body": d["text_chars"] > 1500, "date": bool(a["page"]["meta"].get("og:updated_time") or a["page"]["meta"].get("article:published_time")),
        "author": bool(a["page"]["meta"].get("author")), "language": bool(a["page"].get("language")),
        "internal_links": d["links_internal"] > 5, "meta": bool(a["page"]["meta"]),
        "title": bool(a["page"]["headings"]["h1"]), "company": bool(a["page"]["title"]), "location": d["text_chars"] > 500,
        "salary": any("salary" in k for k in [d["text_preview"].lower()]), "skills": d["text_chars"] > 800,
        "email": bool(d["emails"]), "phone": bool(d["phones"]), "social": bool(d["social_links"]),
        "services": d["text_chars"] > 600, "table_rows": any(t["rows"] > 1 for t in d["tables"]),
        "headers": any(t["headers"] for t in d["tables"]), "text": d["text_chars"] > 300, "links": d["links_internal"] > 0,
    }


FIELD_LABELS = {"sku_gtin": "SKU / GTIN / MPN (product matching key)", "reviews_count": "Review count", "reviews_text": "Review text",
                "category": "Category / breadcrumb", "internal_links": "Internal links", "table_rows": "Table rows"}


def enterprise_view(a: dict, scale: dict, ptype: str) -> dict:
    status = _field_status(a)
    group = GROUP.get(ptype, "general")
    uc, all_fields = [], {}
    for name, who, why, fields, cadence in USE_CASES[group]:
        have = [f for f in fields if status.get(f)]
        uc.append({"name": name, "who": who, "why": why, "cadence": cadence,
                   "fields": [{"field": FIELD_LABELS.get(f, f.replace("_", " ").title()), "found": bool(status.get(f))} for f in fields],
                   "readiness_pct": round(100 * len(have) / len(fields))})
        for f in fields: all_fields[f] = bool(status.get(f))
    ex, rob, prot, rend, diff = a["data"]["extras"], a["robots"], a["protection"], a["rendering"], a["difficulty"]

    compliance = []
    def add(level, title, detail): compliance.append({"level": level, "title": title, "detail": detail})
    if rob.get("found") and not rob.get("allowed", True): add("high", "robots.txt disallows this path", "Enterprise legal teams normally block scraping disallowed paths. Seek permission or use an official API/data feed.")
    elif not rob.get("found"): add("low", "No robots.txt found", "No explicit crawl rules, but Terms of Service still apply.")
    else: add("ok", "robots.txt allows this path", "Honour crawl-delay" + (f" ({rob['crawl_delay']}s)" if rob.get("crawl_delay") else "") + " and keep request rate polite.")
    add("medium", "Terms of Service review", "Many sites prohibit automated access in their ToS. MNCs get legal sign-off per target domain before production scraping.")
    if ex["personal_data"]: add("high", "Personal data present (emails/phones)", "GDPR / India DPDP / CCPA apply. Need a lawful basis, minimisation, retention limits. Prefer not storing personal data.")
    if a["page"]["page_type"] == "login_wall": add("high", "Authenticated content", "Scraping behind login typically breaches ToS and may violate computer-misuse laws.")
    if prot["systems"] or prot["blocked_or_challenged"]: add("medium", "Active bot protection", "Circumventing protection raises legal risk. Prefer official partnerships/APIs for these targets.")
    add("low", "Copyright on content & images", "Facts (prices, stock) are generally safer than reproducing descriptions, reviews or photos.")

    pipeline = [{"need": "Fetching", "detail": "Headless browser (Playwright) cluster" if rend["needs_javascript"] else "Lightweight async HTTP client - cheap and fast"}]
    if ex["api_hints"]: pipeline.append({"need": "Hidden API", "detail": "Possible JSON endpoints found: " + ", ".join(ex["api_hints"][:3]) + " - far more stable than HTML parsing"})
    if prot["systems"] or prot["blocked_or_challenged"]: pipeline.append({"need": "Proxies & anti-bot", "detail": "Residential/rotating proxies, fingerprint management - or buy from a data provider"})
    else: pipeline.append({"need": "Proxies", "detail": "Not needed for low volume; add rotating IPs only when scaling past a few thousand requests/day"})
    pipeline += [
        {"need": "Scheduling", "detail": "Airflow/Cron/queue (e.g. Celery, SQS) at the cadence of the use case"},
        {"need": "Parsing & schema", "detail": "Normalise into a fixed schema (price as number + ISO currency, availability enum)"},
        {"need": "Change detection & history", "detail": "Store snapshots + diffs so analysts see price/stock changes over time"},
        {"need": "Data quality & monitoring", "detail": "Null-rate, price-outlier and selector-breakage alerts - sites change layouts often"},
        {"need": "Delivery", "detail": "Warehouse (Snowflake/BigQuery/S3) + dashboards or API for downstream teams"},
    ]
    if ex["infinite_scroll_hint"]: pipeline.insert(1, {"need": "Pagination/scroll", "detail": "Infinite-scroll / load-more hints found - emulate scrolling or call the paging API"})

    urls = scale.get("sitemap_urls")
    pages = f"~{urls:,} URLs listed in sitemap" if urls else "sitemap not available - crawl discovery needed"
    per_day = urls * 1 if urls else None
    scale_view = {"pages": pages, "sitemap_urls": urls, "has_sitemap": bool(urls),
                  "full_crawl_note": (f"One full refresh = ~{urls:,} requests; at 1 req/s that's ~{round(urls/3600,1)} hours." if urls else "Estimate after crawling category/pagination links."),
                  "maintenance": "Low" if diff["level"] == "Easy" else "Medium" if diff["level"] == "Medium" else "High (expect frequent breakage)"}

    present = sum(status.get(f, False) for f in all_fields)
    return {"use_cases": uc, "compliance": compliance, "pipeline": pipeline, "scale": scale_view,
            "fields": [{"field": FIELD_LABELS.get(f, f.replace("_", " ").title()), "found": v} for f, v in all_fields.items()],
            "overall_readiness_pct": round(100 * present / len(all_fields)) if all_fields else 0,
            "build_vs_buy": ("Build in-house - straightforward target." if diff["level"] == "Easy" else
                             "Hybrid - build parsers, buy proxy/unblocker service." if diff["level"] == "Medium" else
                             "Consider buying a managed scraping API or an official data feed.")}
