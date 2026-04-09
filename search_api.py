#!/usr/bin/env python3
"""
search_api.py — Self-hosted web search API powered by DuckDuckGo.

Endpoints (all under BASE_PATH, default /admin/bot):
    GET  /admin/bot              → Search web UI
    GET  /admin/bot/api/search   → JSON API  (?q=query&max=10)

Run:
    python3 search_api.py

Environment variables (.env):
    SEARCH_API_PORT   (default: 8082)
    SEARCH_API_KEY    (optional, protects the API)
    SEARCH_API_HOST   (default: 0.0.0.0)
"""

import os
import re
import json
import html
import secrets
import asyncio
from urllib.parse import quote_plus, urlencode
from datetime import datetime

# ── Load .env ──
def _load_env():
    env_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
    if os.path.exists(env_path):
        try:
            with open(env_path, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line or line.startswith("#"):
                        continue
                    if "=" in line:
                        k, v = line.split("=", 1)
                        os.environ.setdefault(k.strip(), v.strip())
        except Exception:
            pass

_load_env()

from aiohttp import web, ClientSession, ClientTimeout

# ── Config ──
HOST = os.getenv("SEARCH_API_HOST", "0.0.0.0")
PORT = int(os.getenv("SEARCH_API_PORT", "8082"))
API_KEY = os.getenv("SEARCH_API_KEY", "").strip()
BASE_PATH = "/admin/bot"

# ── DuckDuckGo search ──
DDG_URL = "https://html.duckduckgo.com/html/"
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/120.0.0.0 Safari/537.36"
)


async def ddg_search(query: str, max_results: int = 10) -> list[dict]:
    """Search DuckDuckGo and return a list of {title, url, snippet} dicts."""
    results = []
    if not query.strip():
        return results

    timeout = ClientTimeout(total=15)
    headers = {"User-Agent": USER_AGENT}

    try:
        async with ClientSession(timeout=timeout) as session:
            async with session.post(
                DDG_URL,
                data={"q": query, "b": ""},
                headers=headers,
            ) as resp:
                if resp.status != 200:
                    return results
                body = await resp.text()
    except Exception as e:
        print(f"⚠️ Search error: {e}")
        return results

    # Parse results from DuckDuckGo HTML
    # Each result is in a <div class="result ..."> block
    result_blocks = re.findall(
        r'<div[^>]*class="[^"]*result[^"]*results_links[^"]*"[^>]*>(.*?)</div>\s*</div>',
        body, re.DOTALL
    )

    if not result_blocks:
        # Fallback: try to find result__a links
        links = re.findall(
            r'<a[^>]*class="result__a"[^>]*href="([^"]*)"[^>]*>(.*?)</a>',
            body, re.DOTALL
        )
        snippets = re.findall(
            r'<a[^>]*class="result__snippet"[^>]*>(.*?)</a>',
            body, re.DOTALL
        )

        for i, (url, title) in enumerate(links[:max_results]):
            clean_title = re.sub(r"<[^>]+>", "", title).strip()
            clean_snippet = ""
            if i < len(snippets):
                clean_snippet = re.sub(r"<[^>]+>", "", snippets[i]).strip()

            # DuckDuckGo wraps URLs in a redirect, extract the actual URL
            actual_url = url
            uddg_match = re.search(r'uddg=([^&]+)', url)
            if uddg_match:
                from urllib.parse import unquote
                actual_url = unquote(uddg_match.group(1))

            if clean_title and actual_url:
                results.append({
                    "title": html.unescape(clean_title),
                    "url": actual_url,
                    "snippet": html.unescape(clean_snippet),
                })
    else:
        for block in result_blocks[:max_results]:
            # Extract title + URL
            link_match = re.search(r'<a[^>]*class="result__a"[^>]*href="([^"]*)"[^>]*>(.*?)</a>', block, re.DOTALL)
            snippet_match = re.search(r'class="result__snippet"[^>]*>(.*?)</a>', block, re.DOTALL)

            if link_match:
                url = link_match.group(1)
                title = re.sub(r"<[^>]+>", "", link_match.group(2)).strip()
                snippet = ""
                if snippet_match:
                    snippet = re.sub(r"<[^>]+>", "", snippet_match.group(1)).strip()

                # Extract actual URL from DuckDuckGo redirect
                uddg_match = re.search(r'uddg=([^&]+)', url)
                if uddg_match:
                    from urllib.parse import unquote
                    url = unquote(uddg_match.group(1))

                if title and url:
                    results.append({
                        "title": html.unescape(title),
                        "url": url,
                        "snippet": html.unescape(snippet),
                    })

    return results[:max_results]


# ── Auth middleware ──
def _check_api_key(request) -> bool:
    """If API_KEY is set, verify the request has a matching key."""
    if not API_KEY:
        return True  # No key configured = open access

    # Check header
    header_key = request.headers.get("X-API-Key", "").strip()
    if header_key and secrets.compare_digest(header_key, API_KEY):
        return True

    # Check query param
    param_key = request.query.get("key", "").strip()
    if param_key and secrets.compare_digest(param_key, API_KEY):
        return True

    return False


# ── Handlers ──

async def handle_search_page(request):
    """Render the search web UI."""
    query = request.query.get("q", "").strip()
    results = []
    search_time = 0

    if query:
        start = asyncio.get_event_loop().time()
        results = await ddg_search(query, max_results=15)
        search_time = round((asyncio.get_event_loop().time() - start) * 1000)

    results_html = ""
    if query and results:
        for r in results:
            safe_title = html.escape(r["title"])
            safe_url = html.escape(r["url"])
            safe_snippet = html.escape(r["snippet"])
            # Show a shortened display URL
            display_url = r["url"]
            if len(display_url) > 80:
                display_url = display_url[:77] + "..."
            safe_display_url = html.escape(display_url)

            results_html += f"""
            <div class="result">
                <a href="{safe_url}" class="result-title" target="_blank" rel="noopener">{safe_title}</a>
                <div class="result-url">{safe_display_url}</div>
                <p class="result-snippet">{safe_snippet}</p>
            </div>"""
    elif query:
        results_html = """
        <div class="no-results">
            <div class="no-results-icon">🔍</div>
            <p>No results found for your search.</p>
            <p class="no-results-hint">Try different keywords or check your spelling.</p>
        </div>"""

    stats_html = ""
    if query:
        stats_html = f'<div class="search-stats">{len(results)} results ({search_time}ms)</div>'

    safe_query = html.escape(query)

    page = f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>{"" + safe_query + " — " if query else ""}iDate Search</title>
  <link rel="preconnect" href="https://fonts.googleapis.com">
  <link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
  <link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700&display=swap" rel="stylesheet">
  <style>
    *, *::before, *::after {{ box-sizing: border-box; margin: 0; padding: 0; }}
    body {{
      font-family: 'Inter', system-ui, -apple-system, sans-serif;
      min-height: 100vh;
      background: #070b14;
      color: #e2e8f0;
    }}

    /* ── Header bar ── */
    .header {{
      position: sticky; top: 0; z-index: 100;
      background: rgba(10, 15, 31, 0.92);
      backdrop-filter: blur(16px);
      border-bottom: 1px solid rgba(51, 65, 85, 0.45);
      padding: 14px 24px;
      display: flex; align-items: center; gap: 16px;
    }}
    .logo {{
      display: flex; align-items: center; gap: 10px;
      text-decoration: none; flex-shrink: 0;
    }}
    .logo-icon {{
      width: 36px; height: 36px;
      background: linear-gradient(135deg, #6366f1, #8b5cf6);
      border-radius: 10px;
      display: grid; place-items: center;
      box-shadow: 0 4px 12px rgba(99,102,241,0.3);
    }}
    .logo-icon svg {{ color: #fff; }}
    .logo-text {{
      font-weight: 700; font-size: 16px;
      background: linear-gradient(135deg, #c7d2fe, #e0e7ff);
      -webkit-background-clip: text; -webkit-text-fill-color: transparent;
    }}

    /* ── Search bar in header ── */
    .header-search {{
      flex: 1; max-width: 680px;
    }}
    .header-search form {{
      display: flex; gap: 8px;
    }}
    .header-search input {{
      flex: 1; padding: 10px 16px;
      border-radius: 10px;
      border: 1px solid rgba(51, 65, 85, 0.6);
      background: rgba(2, 6, 23, 0.5);
      color: #e2e8f0;
      font-family: inherit; font-size: 14px;
      outline: none;
      transition: border-color 0.2s, box-shadow 0.2s;
    }}
    .header-search input:focus {{
      border-color: #6366f1;
      box-shadow: 0 0 0 3px rgba(99,102,241,0.18);
    }}
    .header-search button {{
      padding: 10px 20px;
      border-radius: 10px; border: none;
      background: linear-gradient(135deg, #6366f1, #8b5cf6);
      color: #fff; font-family: inherit;
      font-size: 14px; font-weight: 600;
      cursor: pointer;
      box-shadow: 0 4px 14px rgba(99,102,241,0.35);
      transition: transform 0.15s, box-shadow 0.15s;
    }}
    .header-search button:hover {{
      transform: translateY(-1px);
      box-shadow: 0 6px 20px rgba(99,102,241,0.45);
    }}

    /* ── Hero (shown when no query) ── */
    .hero {{
      display: flex; flex-direction: column; align-items: center;
      justify-content: center;
      min-height: calc(100vh - 65px);
      padding: 40px 24px;
      animation: fadeIn 0.6s both;
    }}
    @keyframes fadeIn {{ from {{ opacity: 0; transform: translateY(16px); }} }}
    .hero-title {{
      font-size: 48px; font-weight: 700;
      background: linear-gradient(135deg, #c7d2fe, #8b5cf6, #6366f1);
      -webkit-background-clip: text; -webkit-text-fill-color: transparent;
      margin-bottom: 12px;
    }}
    .hero-subtitle {{
      color: #64748b; font-size: 16px; margin-bottom: 32px;
    }}
    .hero-search {{
      width: min(600px, 100%);
    }}
    .hero-search form {{
      display: flex; gap: 10px;
    }}
    .hero-search input {{
      flex: 1; padding: 14px 20px;
      border-radius: 12px;
      border: 1px solid rgba(99, 102, 241, 0.25);
      background: rgba(15, 23, 42, 0.65);
      backdrop-filter: blur(12px);
      color: #e2e8f0;
      font-family: inherit; font-size: 16px;
      outline: none;
      transition: border-color 0.2s, box-shadow 0.2s;
    }}
    .hero-search input:focus {{
      border-color: #6366f1;
      box-shadow: 0 0 0 4px rgba(99,102,241,0.18);
    }}
    .hero-search button {{
      padding: 14px 28px;
      border-radius: 12px; border: none;
      background: linear-gradient(135deg, #6366f1, #8b5cf6);
      color: #fff; font-family: inherit;
      font-size: 16px; font-weight: 600;
      cursor: pointer;
      box-shadow: 0 4px 14px rgba(99,102,241,0.35);
      transition: transform 0.15s;
    }}
    .hero-search button:hover {{ transform: translateY(-2px); }}

    .hero-features {{
      display: flex; gap: 32px; margin-top: 48px;
      color: #64748b; font-size: 13px;
    }}
    .hero-features div {{
      display: flex; align-items: center; gap: 8px;
    }}

    /* ── Results area ── */
    .results-container {{
      max-width: 760px;
      padding: 24px 24px 60px;
      animation: fadeIn 0.4s both;
    }}
    .search-stats {{
      color: #64748b; font-size: 13px; margin-bottom: 20px;
    }}
    .result {{
      margin-bottom: 28px;
      padding-bottom: 24px;
      border-bottom: 1px solid rgba(51, 65, 85, 0.3);
    }}
    .result:last-child {{ border-bottom: none; }}
    .result-title {{
      font-size: 18px; font-weight: 600;
      color: #818cf8;
      text-decoration: none;
      display: block;
      transition: color 0.15s;
    }}
    .result-title:hover {{ color: #a5b4fc; text-decoration: underline; }}
    .result-url {{
      font-size: 13px; color: #22c55e;
      margin: 4px 0 8px;
      word-break: break-all;
    }}
    .result-snippet {{
      font-size: 14px; color: #94a3b8;
      line-height: 1.6;
    }}

    /* ── No results ── */
    .no-results {{
      text-align: center; padding: 80px 20px;
    }}
    .no-results-icon {{ font-size: 48px; margin-bottom: 16px; }}
    .no-results p {{ color: #94a3b8; font-size: 16px; }}
    .no-results-hint {{ color: #64748b; font-size: 14px; margin-top: 8px; }}

    /* ── Animated background ── */
    .bg {{
      position: fixed; inset: 0; z-index: -1;
      background: linear-gradient(135deg, #0c1222, #0a0f1f 40%, #101829 70%, #0c1222);
    }}
    .orb {{
      position: absolute; border-radius: 50%; filter: blur(80px); opacity: 0.2;
      animation: drift 18s ease-in-out infinite alternate;
    }}
    .orb-1 {{ width: 400px; height: 400px; background: #6366f1; top: -10%; left: -5%; }}
    .orb-2 {{ width: 350px; height: 350px; background: #8b5cf6; bottom: -15%; right: -8%; animation-delay: -6s; }}
    @keyframes drift {{
      0% {{ transform: translate(0, 0) scale(1); }}
      50% {{ transform: translate(30px, -20px) scale(1.08); }}
      100% {{ transform: translate(-20px, 15px) scale(0.95); }}
    }}

    /* ── Responsive ── */
    @media (max-width: 640px) {{
      .hero-title {{ font-size: 32px; }}
      .hero-features {{ flex-direction: column; gap: 12px; }}
      .header {{ flex-wrap: wrap; }}
      .logo-text {{ display: none; }}
    }}
  </style>
</head>
<body>
  <div class="bg">
    <div class="orb orb-1"></div>
    <div class="orb orb-2"></div>
  </div>

  {"" if not query else f'''
  <div class="header">
    <a href="{BASE_PATH}" class="logo">
      <div class="logo-icon">
        <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
          <circle cx="11" cy="11" r="8"/><path d="m21 21-4.3-4.3"/>
        </svg>
      </div>
      <span class="logo-text">iDate Search</span>
    </a>
    <div class="header-search">
      <form method="get" action="{BASE_PATH}">
        <input type="text" name="q" value="{safe_query}" placeholder="Search the web..." autofocus>
        <button type="submit">Search</button>
      </form>
    </div>
  </div>
  '''}

  {"" if query else f'''
  <div class="hero">
    <h1 class="hero-title">iDate Search</h1>
    <p class="hero-subtitle">Your private, self-hosted web search engine</p>
    <div class="hero-search">
      <form method="get" action="{BASE_PATH}">
        <input type="text" name="q" placeholder="Search the web..." autofocus autocomplete="off">
        <button type="submit">Search</button>
      </form>
    </div>
    <div class="hero-features">
      <div>🔒 Private</div>
      <div>⚡ Fast</div>
      <div>🌐 DuckDuckGo Powered</div>
    </div>
  </div>
  '''}

  {"" if not query else f'''
  <div class="results-container">
    {stats_html}
    {results_html}
  </div>
  '''}

</body>
</html>"""

    return web.Response(text=page, content_type="text/html")


async def handle_api_search(request):
    """JSON API endpoint for search."""
    if not _check_api_key(request):
        return web.json_response(
            {"ok": False, "error": "Invalid or missing API key. Pass ?key=YOUR_KEY or header X-API-Key."},
            status=401
        )

    query = request.query.get("q", "").strip()
    if not query:
        return web.json_response(
            {"ok": False, "error": "Missing query parameter 'q'"},
            status=400
        )

    max_results = min(int(request.query.get("max", "10")), 25)

    start = asyncio.get_event_loop().time()
    results = await ddg_search(query, max_results=max_results)
    elapsed = round((asyncio.get_event_loop().time() - start) * 1000)

    return web.json_response({
        "ok": True,
        "query": query,
        "count": len(results),
        "elapsed_ms": elapsed,
        "results": results,
        "timestamp": datetime.utcnow().isoformat() + "Z",
    })


async def handle_api_status(request):
    """Health check endpoint."""
    import time
    return web.json_response({
        "ok": True,
        "service": "iDate Search API",
        "version": "1.0.0",
        "uptime_seconds": round(time.time() - _start_time) if _start_time else 0,
        "timestamp": datetime.utcnow().isoformat() + "Z",
    })


# ── App setup ──
_start_time = 0


def create_app():
    app = web.Application()

    # Web UI
    app.router.add_get(BASE_PATH, handle_search_page)
    app.router.add_get(f"{BASE_PATH}/", handle_search_page)

    # JSON API
    app.router.add_get(f"{BASE_PATH}/api/search", handle_api_search)
    app.router.add_get(f"{BASE_PATH}/api/status", handle_api_status)

    # Redirect root to base path
    async def redirect_root(request):
        raise web.HTTPFound(BASE_PATH)
    app.router.add_get("/", redirect_root)

    return app


def main():
    global _start_time
    import time
    _start_time = time.time()

    app = create_app()

    print(f"🔍 iDate Search API starting...")
    print(f"   ├── Host:     {HOST}")
    print(f"   ├── Port:     {PORT}")
    print(f"   ├── Web UI:   http://{HOST}:{PORT}{BASE_PATH}")
    print(f"   ├── JSON API: http://{HOST}:{PORT}{BASE_PATH}/api/search?q=test")
    print(f"   ├── Status:   http://{HOST}:{PORT}{BASE_PATH}/api/status")
    print(f"   └── API Key:  {'✅ Required' if API_KEY else '⚠️  No key set (open access)'}")

    web.run_app(app, host=HOST, port=PORT, print=None)


if __name__ == "__main__":
    main()
