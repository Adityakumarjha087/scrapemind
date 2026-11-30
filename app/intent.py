"""Infer what a customer scraping this page most likely wants, and whether the page can deliver it."""

NEEDS = {
    "ecommerce_product": [
        ("Product name & brand", "Catalogue building, competitor matching", lambda d: bool(d["products"]) or bool(d["headings"]["h1"])),
        ("Price & currency", "Price monitoring / dynamic repricing", lambda d: d["prices_found"] > 0 or any(p.get("price") for p in d["products"])),
        ("Availability / stock", "Stock alerts, supply tracking", lambda d: any(p.get("availability") for p in d["products"])),
        ("Ratings & review count", "Reputation and quality benchmarking", lambda d: any(p.get("rating") for p in d["products"])),
        ("Images", "Catalogue enrichment", lambda d: d["images"] > 0),
    ],
    "ecommerce_listing": [
        ("All products on page", "Market / assortment mapping", lambda d: len(d["products"]) > 0),
        ("Prices per product", "Competitor price tracking", lambda d: d["prices_found"] > 0),
        ("Pagination to reach full catalogue", "Complete catalogue coverage", lambda d: d["has_pagination"]),
        ("Product detail links", "Second-level crawl for specs and reviews", lambda d: d["links_internal"] > 0),
    ],
    "article": [
        ("Headline, author, date", "Media monitoring, citation", lambda d: bool(d["headings"]["h1"])),
        ("Full article text", "Sentiment, summarisation, NLP datasets", lambda d: d["text_chars"] > 1500),
        ("Related links", "Topic graph, backlink discovery", lambda d: d["links_internal"] > 5),
    ],
    "job": [
        ("Job title & company", "Hiring-trend analysis", lambda d: bool(d["headings"]["h1"])),
        ("Location, salary, requirements", "Salary benchmarking, skill demand", lambda d: d["text_chars"] > 800),
        ("Apply link / contact", "Lead generation", lambda d: bool(d["emails"]) or bool(d["forms"])),
    ],
    "business": [
        ("Contact details (email/phone)", "Lead generation, outreach", lambda d: bool(d["emails"] or d["phones"])),
        ("Social profiles", "Brand/competitor research", lambda d: bool(d["social_links"])),
        ("Services / offerings text", "Competitor positioning analysis", lambda d: d["text_chars"] > 600),
    ],
    "data_table": [
        ("Tabular records", "Dataset extraction, analytics", lambda d: bool(d["tables"])),
        ("Column headers", "Schema discovery", lambda d: any(t["headers"] for t in d["tables"])),
    ],
    "general_website": [
        ("Page text content", "Content analysis, SEO audit", lambda d: d["text_chars"] > 300),
        ("Internal links", "Site structure / crawl map", lambda d: d["links_internal"] > 0),
        ("Contact details", "Lead generation", lambda d: bool(d["emails"] or d["phones"])),
    ],
}
NEEDS["recipe"] = NEEDS["event"] = NEEDS["general_website"]
NEEDS["login_wall"] = [("Public data", "This page requires login - public data is limited", lambda d: d["text_chars"] > 300)]

LABELS = {
    "ecommerce_product": "E-commerce product page", "ecommerce_listing": "E-commerce listing / catalogue",
    "article": "News / blog article", "job": "Job posting", "business": "Business / company site",
    "data_table": "Data / table page", "general_website": "General website", "recipe": "Recipe page",
    "event": "Event page", "login_wall": "Login-gated page",
}
GOALS = {
    "ecommerce_product": "Most customers scraping product pages want **price tracking, stock monitoring and competitor intelligence**.",
    "ecommerce_listing": "Most customers scraping catalogues want **full-assortment price comparison and product discovery**.",
    "article": "Most customers scraping articles want **content aggregation, sentiment and trend monitoring**.",
    "job": "Most customers scraping jobs want **hiring-trend, salary and skills analysis**.",
    "business": "Most customers scraping company sites want **leads (emails/phones) and competitor positioning**.",
    "data_table": "Most customers scraping tables want **a clean structured dataset (CSV/DB)**.",
}


def infer_intent(analysis: dict) -> dict:
    ptype = analysis["page"]["page_type"]
    d = {**analysis["data"], "headings": analysis["page"]["headings"]}
    rows = []
    for need, why, check in NEEDS.get(ptype, NEEDS["general_website"]):
        rows.append({"need": need, "why": why, "available": bool(check(d))})
    got = sum(r["available"] for r in rows)
    coverage = round(100 * got / len(rows)) if rows else 0
    return {"page_type_label": LABELS.get(ptype, ptype), "likely_goal": GOALS.get(ptype, "Most customers want **structured, reusable data** from this page."),
            "needs": rows, "coverage_pct": coverage}
