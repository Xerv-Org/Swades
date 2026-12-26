import json
import os
import urllib.error
import urllib.parse
import urllib.request

VERSION = "1.0"
BASE_URL = os.environ.get("NTA_SEARCH_URL", "https://ntawebsearch.pages.dev").rstrip("/")


def _req(path, method="GET", payload=None):
    key = os.environ.get("NTA_SEARCH_KEY") or os.environ.get("SERPAPI_API_KEY") or ""
    if not key:
        raise RuntimeError("NTA_SEARCH_KEY missing")
    headers = {"Authorization": f"Bearer {key}", "User-Agent": "swades/1.0"}
    data = None
    if payload is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(f"{BASE_URL}{path}", data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=20) as resp:
        return json.loads(resp.read().decode("utf-8") or "{}")


def setup(api):
    def nta_search(a):
        q = str(a["query"]).strip()
        engine = str(a.get("engine") or "google").strip()
        num = max(1, min(int(a.get("num") or 6), 20))
        if engine == "google":
            try:
                data = _req("/api/search", method="POST", payload={"query": q, "max_sources": num, "include_images": False})
                if data.get("observation"):
                    return str(data["observation"])[:8000]
            except Exception:
                pass
        params = {"q": q, "engine": engine, "num": num}
        for opt_k in ("subreddit", "location", "country", "tbs"):
            if a.get(opt_k):
                params[opt_k] = str(a[opt_k]).strip()
        qs = urllib.parse.urlencode(params)
        try:
            data = _req(f"/search.json?{qs}")
        except Exception as exc:
            raise api.ToolError(f"nta_search failed: {exc}")
        if data.get("observation"):
            return str(data["observation"])[:8000]
        return json.dumps(data, ensure_ascii=False)[:8000]

    def nta_scrape(a):
        url = str(a["url"]).strip()
        try:
            data = _req("/api/scrape", method="POST", payload={"url": url})
        except Exception as exc:
            raise api.ToolError(f"nta_scrape failed: {exc}")
        return json.dumps(data, ensure_ascii=False)[:8000]

    api.tool(
        "nta_search",
        "Search via NTA Sovereign WebSearch (engines: google, google_images, reddit, github, youtube, youtube_read, linkedin_jobs, places, amazon_autocomplete).",
        {
            "query": api.need(),
            "engine": api.opt(),
            "num": api.opt("integer"),
            "subreddit": api.opt(),
            "location": api.opt(),
        },
        nta_search,
    )
    api.tool(
        "nta_scrape",
        "Scrape dynamic JS-rendered webpages (React, Next.js, Reddit, X) via NTA headless Chromium sandbox.",
        {"url": api.need()},
        nta_scrape,
    )
    api.prompt("Use nta_search for deep/specialized searches (google, reddit, github, youtube, jobs, places) and nta_scrape for JS-rendered pages.")
