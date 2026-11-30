# ScrapeMind
Paste a URL → the agent fetches it safely and reports **how it can be scraped** and **what a customer wants from it**.

Run: `./run.sh` → http://localhost:8000 · Tests: `.venv/bin/python -m pytest`

Pipeline: `fetcher` (SSRF guard, robots.txt, redirects) → `analyzer` (JS vs static, frameworks, bot protection, JSON-LD/OG, products, contacts, pagination, selectors, difficulty score, strategy) → `intent` (page-type → customer data needs, coverage %) → `agent` (briefing; Claude if `ANTHROPIC_API_KEY` set, else rules).
JS sites: auto-renders in headless Chromium (Playwright) when the plain fetch looks JS-built or is blocked; also lists the JSON APIs the page calls. Modes: auto / always / never.
Setup: `.venv/bin/playwright install chromium`. Tests: 62 (local fixture server + real Chromium); `SCRAPEMIND_ALLOW_PRIVATE=1` is set by tests only.
Limits: sites with strong bot walls (Etsy, NYT, Naukri...) block headless Chromium too - reported honestly, not bypassed.
