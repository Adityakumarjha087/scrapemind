import os
os.environ["SCRAPEMIND_RATE_LIMIT"] = "100000"
os.environ["SCRAPEMIND_ALLOW_PRIVATE"] = "1"  # fixture server lives on 127.0.0.1
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

LD = json.dumps({"@context": "https://schema.org", "@type": "Product", "name": "Widget Pro", "sku": "W-1", "gtin13": "0123456789012",
                 "brand": {"@type": "Brand", "name": "Acme"}, "description": "A great widget",
                 "offers": {"@type": "Offer", "price": "19.99", "priceCurrency": "USD", "availability": "https://schema.org/InStock",
                            "seller": {"@type": "Organization", "name": "Acme Store"}},
                 "aggregateRating": {"ratingValue": "4.6", "reviewCount": "88"}})
FILLER = "<p>" + "Lorem ipsum dolor sit amet consectetur. " * 60 + "</p>"
PAGES = {
    "/static-product": ("text/html", f"<html lang='en'><head><title>Widget</title><script type='application/ld+json'>{LD}</script></head><body><nav class='breadcrumb'><a>Home</a><a>Widgets</a></nav><h1>Widget Pro</h1><p class='price'>$19.99</p><del>$29.99</del><button class='add-to-cart'>Add</button><div class='reviews'>reviews</div><p>Free shipping, sold by Acme</p><img src='/a.png' alt='w'></body></html>"),
    "/js-product": ("text/html", "<html><head><title>JS</title></head><body><div id='root'></div><script>document.getElementById('root').innerHTML='<h1>Rendered Gadget</h1><p class=\"price\">$9.50</p>'+'<p>" + "Dynamic content here. " * 40 + "</p>';</script>" + "<script src='/x.js'></script>" * 5 + "</body></html>"),
    "/spa-api": ("text/html", "<html><body><div id='app'></div><script>fetch('/api/items').then(r=>r.json()).then(d=>{document.getElementById('app').innerHTML='<h1>Items</h1>'+d.items.map(i=>'<div class=\"product-card\"><h3>'+i.n+'</h3><span>$'+i.p+'</span></div>').join('')+'<p>" + "More text. " * 60 + "</p>'})</script>" + "<script src='/y.js'></script>" * 5 + "</body></html>"),
    "/api/items": ("application/json", json.dumps({"items": [{"n": f"Item{i}", "p": 10 + i} for i in range(6)]})),
    "/article": ("text/html", f"<html lang='en'><head><title>News</title><meta name='author' content='Jane'><meta property='article:published_time' content='2026-01-01'></head><body><article><h1>Big News</h1>{FILLER * 3}</article><a href='/a'>1</a><a href='/b'>2</a><a href='/c'>3</a><a href='/d'>4</a><a href='/e'>5</a><a href='/f'>6</a></body></html>"),
    "/table": ("text/html", "<html><body><h1>Stats</h1><table><tr><th>Year</th><th>Value</th></tr><tr><td>2020</td><td>1</td></tr><tr><td>2021</td><td>2</td></tr></table></body></html>"),
    "/contact": ("text/html", f"<html><body><h1>Acme Inc</h1><p>Email: hello@acme.com Phone: +1 415 555 2671</p><a href='https://twitter.com/acme'>tw</a>{FILLER}</body></html>"),
    "/login": ("text/html", "<html><body><form action='/l' method='post'><input name='u'><input type='password' name='p'></form></body></html>"),
    "/blocked": ("text/html", "<html><title>Just a moment...</title><body>Verify you are human <div class='g-recaptcha'></div></body></html>"),
    "/empty": ("text/html", ""),
    "/malformed": ("text/html", "<html><body><div><p>Unclosed <b>tags <table><tr><td>x<h1>weird</body>"),
    "/json": ("application/json", "{\"a\":1}"),
    "/pdf": ("application/pdf", "%PDF-1.4"),
    "/robots.txt": ("text/plain", "User-agent: *\nDisallow: /private\nCrawl-delay: 3\nSitemap: http://{host}/sitemap.xml"),
    "/sitemap.xml": ("application/xml", "<urlset>" + "".join(f"<url><loc>http://x/p{i}</loc></url>" for i in range(50)) + "</urlset>"),
    "/private": ("text/html", "<html><body><h1>Secret</h1></body></html>"),
}


class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass

    def do_GET(self):
        path = self.path.split("?")[0]
        if path == "/redirect":
            self.send_response(302); self.send_header("Location", "/static-product"); self.end_headers(); return
        if path == "/loop":
            self.send_response(302); self.send_header("Location", "/loop"); self.end_headers(); return
        if path == "/to-private":
            self.send_response(302); self.send_header("Location", "http://169.254.169.254/latest"); self.end_headers(); return
        if path == "/forbidden":
            self.send_response(403); self.send_header("server", "cloudflare"); self.send_header("cf-ray", "abc"); self.send_header("Content-Type", "text/html"); self.end_headers()
            self.wfile.write(b"<html><title>Access denied</title>captcha</html>"); return
        if path == "/rate":
            self.send_response(429); self.send_header("Retry-After", "30"); self.send_header("Content-Type", "text/html"); self.end_headers(); self.wfile.write(b"<html>slow down</html>"); return
        if path == "/boom":
            self.send_response(500); self.send_header("Content-Type", "text/html"); self.end_headers(); self.wfile.write(b"<html>err</html>"); return
        if path == "/slow":
            import time; time.sleep(3)
        if path == "/huge":
            body = ("<html><body>" + "<p>x</p>" * 600000 + "</body></html>").encode()
            self.send_response(200); self.send_header("Content-Type", "text/html"); self.end_headers(); self.wfile.write(body); return
        if path == "/latin1":
            self.send_response(200); self.send_header("Content-Type", "text/html; charset=latin-1"); self.end_headers()
            self.wfile.write("<html><body><h1>Caf\xe9</h1></body></html>".encode("latin-1")); return
        if path == "/badcharset":
            self.send_response(200); self.send_header("Content-Type", "text/html; charset=nonsense"); self.end_headers(); self.wfile.write(b"<html><h1>ok</h1></html>"); return
        if path in PAGES:
            ct, body = PAGES[path]
            body = body.replace("{host}", self.headers.get("Host", ""))
            self.send_response(200); self.send_header("Content-Type", ct); self.end_headers(); self.wfile.write(body.encode()); return
        self.send_response(404); self.send_header("Content-Type", "text/html"); self.end_headers(); self.wfile.write(b"<html><h1>Not Found</h1></html>")


@pytest.fixture(scope="session")
def site():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()
