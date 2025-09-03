import os
import re
import json
import asyncio
from typing import List, Dict, Any, Tuple

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse

import httpx
from bs4 import BeautifulSoup
import google.generativeai as genai
from urllib.parse import urlparse

APP_TITLE = "goResearchForMe"
app = FastAPI(title=APP_TITLE)

INDEX_HTML = """
<!doctype html>
<html>
  <head>
    <meta charset=\"utf-8\" />
    <meta name=\"viewport\" content=\"width=device-width, initial-scale=1\" />
    <title>Person Report</title>
    <style>
      body { font-family: -apple-system, system-ui, Segoe UI, Roboto, Helvetica, Arial, sans-serif; margin: 40px; max-width: 860px; }
      .container { display: flex; gap: 8px; }
      input[type=text] { flex: 1; padding: 10px; font-size: 16px; }
      button { padding: 10px 16px; font-size: 16px; }
      #output { white-space: pre-wrap; line-height: 1.5; }
    </style>
  </head>
  <body>
    <h1>Generate Person Report</h1>
    <div class=\"container\">
      <input id=\"nameInput\" type=\"text\" placeholder=\"Enter full name (e.g., Barack Obama)\" />
      <button id=\"goBtn\">Generate</button>
    </div>
    <p id=\"status\"></p>
    <div id=\"output\"></div>
    <script>
      const btn = document.getElementById('goBtn');
      const nameInput = document.getElementById('nameInput');
      const status = document.getElementById('status');
      const output = document.getElementById('output');

      btn.onclick = async () => {
        const name = nameInput.value.trim();
        if (!name) { alert('Enter a name'); return; }
        status.textContent = 'Working...';
        output.textContent = '';
        try {
          const res = await fetch('/api/report', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ name }) });
          const text = await res.text();
          status.textContent = '';
          output.textContent = text;
        } catch (e) {
          status.textContent = 'Error generating report';
          output.textContent = e.toString();
        }
      };
    </script>
  </body>
</html>
"""

@app.get("/", response_class=HTMLResponse)
def index():
    return HTMLResponse(INDEX_HTML)

# Broader generic queries (still no site filters)
MIN_QUERIES = [
    '"{name}"',
    '"{name}" bio',
    '"{name}" about',
    '"{name}" interview',
    '"{name}" profile',
    '"{name}" portfolio',
]

# Block specific sources from fetching (Twitter/X, Wikipedia, Instagram)
BLOCKED_DOMAINS = {
    "twitter.com", "www.twitter.com", "x.com", "www.x.com",
    "instagram.com", "www.instagram.com",
    "wikipedia.org", "en.wikipedia.org"
}

# High-signal URL patterns and domain hints for ranking
HIGH_SIGNAL_PATH_HINTS = ("/about", "/team", "/people", "/bio", "/speaker", "/talk", "/faculty", "/profile")
PERSONAL_TLDS = (".me", ".dev", ".io")
NEWS_DOMAINS = {"nytimes.com", "bloomberg.com", "wsj.com", "washingtonpost.com", "bbc.com", "theguardian.com"}
LOW_SIGNAL_DOMAINS = {"pinterest.com", "quora.com", "fandom.com"}

async def cse_search(client: httpx.AsyncClient, key: str, cx: str, q: str) -> List[Dict[str, Any]]:
    url = "https://www.googleapis.com/customsearch/v1"
    params = {"key": key, "cx": cx, "q": q, "num": 5}
    r = await client.get(url, params=params, timeout=10)
    r.raise_for_status()
    data = r.json()
    return data.get("items", [])

async def fetch_page(client: httpx.AsyncClient, url: str) -> Dict[str, Any]:
    try:
        for dom in BLOCKED_DOMAINS:
            if dom in url:
                return {"url": url, "ok": False}
        r = await client.get(url, timeout=10, headers={"User-Agent": "Mozilla/5.0 (ResearchBot)"})
        ctype = r.headers.get("content-type", "")
        if r.status_code != 200 or ("text" not in ctype and "html" not in ctype):
            return {"url": url, "ok": False}
        soup = BeautifulSoup(r.text, "lxml")
        text = soup.get_text(" ", strip=True)
        title = soup.title.string if soup.title else url
        # Extract JSON-LD Person objects
        jsonld_objs: List[Dict[str, Any]] = []
        for tag in soup.find_all("script", attrs={"type": "application/ld+json"}):
            try:
                data = json.loads(tag.string or "{}")
            except Exception:
                continue
            def collect_person(obj: Any):
                if isinstance(obj, dict):
                    t = obj.get("@type")
                    if t == "Person" or (isinstance(t, list) and "Person" in t):
                        jsonld_objs.append(obj)
                    # Also traverse graph/nested
                    for k, v in obj.items():
                        if isinstance(v, (dict, list)):
                            collect_person(v)
                elif isinstance(obj, list):
                    for it in obj:
                        collect_person(it)
            collect_person(data)
        return {"url": url, "ok": True, "title": title, "text": text[:10000], "jsonld": jsonld_objs}
    except Exception:
        return {"url": url, "ok": False}

def score_candidate(c: Dict[str, str]) -> Tuple[int, int]:
    url = c.get("url", "")
    title = (c.get("title") or "").lower()
    parsed = urlparse(url)
    host = parsed.netloc.lower()
    path = parsed.path.lower()
    score = 0
    # Prefer .edu and company/team/bio pages
    if host.endswith(".edu"):
        score += 5
    if any(h in path for h in HIGH_SIGNAL_PATH_HINTS):
        score += 3
    # Personal TLDs modest boost
    if any(host.endswith(tld) for tld in PERSONAL_TLDS):
        score += 2
    # Reputable news modest boost
    if any(host.endswith(nd) or host == nd for nd in NEWS_DOMAINS):
        score += 2
    # Titles indicating bios
    if any(k in title for k in ["bio", "profile", "about", "speaker", "talk", "portfolio"]):
        score += 2
    # Penalize low-signal
    if any(host.endswith(ld) or host == ld for ld in LOW_SIGNAL_DOMAINS):
        score -= 3
    return (score, -len(path))  # tie-breaker prefers shorter paths

def rank_and_select_candidates(candidates: List[Dict[str, str]], max_urls: int = 10) -> List[str]:
    # Sort by score and diversify by domain
    ranked = sorted(candidates, key=score_candidate, reverse=True)
    seen_domains = set()
    selected_urls: List[str] = []
    for c in ranked:
        url = c.get("url")
        if not url:
            continue
        host = urlparse(url).netloc
        if host in seen_domains:
            continue
        if any(dom in url for dom in BLOCKED_DOMAINS):
            continue
        selected_urls.append(url)
        seen_domains.add(host)
        if len(selected_urls) >= max_urls:
            break
    return selected_urls

def extract_basic_facts(pages: List[Dict[str, Any]], name: str) -> Dict[str, Any]:
    facts: Dict[str, Any] = {"evidence": []}
    for p in pages:
        if not p.get("ok"):
            continue
        url = p["url"]
        text = p.get("text", "")
        low = text.lower()
        # Prefer JSON-LD Person when available
        jsonld = p.get("jsonld") or []
        for obj in jsonld[:2]:
            jt = obj.get("jobTitle")
            works = obj.get("worksFor")
            if isinstance(works, dict):
                works = works.get("name")
            alumni = obj.get("alumniOf")
            if isinstance(alumni, dict):
                alumni = alumni.get("name")
            if isinstance(alumni, list):
                alumni = ", ".join([a.get("name") if isinstance(a, dict) else str(a) for a in alumni])
            desc = obj.get("description")
            parts = []
            if jt and works:
                parts.append(f"{name} is {jt} at {works}.")
            elif jt:
                parts.append(f"{name} is {jt}.")
            if alumni:
                parts.append(f"Alumni of {alumni}.")
            if desc and len(desc) > 40:
                parts.append(desc)
            if parts:
                snippet = " ".join(parts)
                facts["evidence"].append({"snippet": snippet[:300], "url": url, "title": p.get("title", url)})
        # Heuristic snippets from page text
        snippet = None
        for kw in [" is a ", " is an ", " works at ", " founder of ", " co-founder ", " serves as "]:
            idx = low.find(kw)
            if idx != -1:
                snippet = text[max(0, idx-80): idx+220]
                break
        if not snippet:
            for kw in [" graduated from ", " earned a ", " received a ", " holds a ", " alma mater "]:
                idx = low.find(kw)
                if idx != -1:
                    snippet = text[max(0, idx-80): idx+220]
                    break
        if not snippet:
            snippet = text[:280]
        facts["evidence"].append({"snippet": (snippet or "").strip(), "url": url, "title": p.get("title", url)})
    return facts

async def summarize_with_gemini(name: str, facts: Dict[str, Any], stats: Dict[str, int]) -> str:
    api_key = os.getenv("GOOGLE_GEMINI_API_KEY") or os.getenv("GEMINI_API_KEY")
    evidence_lines: List[str] = []
    # Keep diverse top snippets
    for i, e in enumerate(facts.get("evidence", [])[:8], start=1):
        evidence_lines.append(f"- [{i}] {e.get('title','')} — {e.get('snippet','')[:300]}\n{e.get('url')}")
    if not api_key:
        return f"Report for {name}\n\n" + "\n\n".join([ev for ev in (e.get('snippet','') for e in facts.get('evidence', [])[:6]) if ev])
    genai.configure(api_key=api_key)
    model = genai.GenerativeModel("gemini-2.5-flash")
    prompt = f"""
Write a concise, paragraph-only profile of {name} using ONLY the EVIDENCE below.
- Do not include bullet points, JSON, or citations.
- Synthesize a coherent narrative (6–9 sentences) covering present role, notable past roles, education if present, notable projects/talks/publications, and location if present.
- Avoid speculation; if unsure, omit.

EVIDENCE:\n{os.linesep.join(evidence_lines)}
"""
    stats["llm_calls"] = stats.get("llm_calls", 0) + 1
    resp = await asyncio.to_thread(model.generate_content, prompt)
    summary = resp.text.strip() if hasattr(resp, "text") else str(resp)
    return summary

async def controller_decide(name: str, evidence_snippets: List[Dict[str, str]], candidates: List[Dict[str, str]], budget: Dict[str, int], stats: Dict[str, int]) -> Dict[str, Any]:
    api_key = os.getenv("GOOGLE_GEMINI_API_KEY") or os.getenv("GEMINI_API_KEY")
    if not api_key:
        return {"status": "stop", "reasons": "No model key"}
    genai.configure(api_key=api_key)
    model = genai.GenerativeModel("gemini-2.5-flash")
    ev_lines = []
    for i, e in enumerate(evidence_snippets[:6], start=1):
        dom = urlparse(e.get("url", "")).netloc
        ev_lines.append(f"{i}) {e.get('snippet','')[:220]} — {dom}")
    cand_lines = []
    for i, c in enumerate(candidates[:10]):
        dom = urlparse(c.get("url", "")).netloc
        cand_lines.append(f"{i}) {c.get('title','')[:90]} — {dom} — {c.get('snippet','')[:140]}")
    prompt = f"""
You are a research controller for "{name}".
Goal: Decide if the current evidence is enough for a well-rounded bio. If not, propose at most 2 new queries and pick up to 3 URLs from CANDIDATES to fetch next. Stay strictly within the given budget.

Return JSON ONLY with keys: status ("stop"|"continue"), reasons (string), next_queries (array<=2), choose_from_urls (array<=3 of integers referencing the candidate indices).

Current evidence:
{os.linesep.join(ev_lines)}

Candidates:
{os.linesep.join(cand_lines)}

Remaining budget: {json.dumps(budget)}

Decide strictly by expected information gain (career, projects, education, notable mentions, location). Avoid social chatter and low-signal directories. If coverage is already broad and coherent, "stop".
"""
    stats["llm_calls"] = stats.get("llm_calls", 0) + 1
    resp = await asyncio.to_thread(model.generate_content, prompt)
    text = resp.text if hasattr(resp, "text") else str(resp)
    obj = None
    try:
        obj = json.loads(text)
    except Exception:
        m = re.search(r"\{[\s\S]*\}", text)
        if m:
            try:
                obj = json.loads(m.group(0))
            except Exception:
                obj = None
    if not isinstance(obj, dict):
        return {"status": "stop", "reasons": "Unparseable controller output"}
    status = obj.get("status", "stop")
    if status not in ("stop", "continue"):
        status = "stop"
    next_queries = obj.get("next_queries") or []
    choose = obj.get("choose_from_urls") or []
    next_queries = next_queries[: max(0, budget.get("queries_left", 0))][:2]
    choose = [i for i in choose if isinstance(i, int)][: max(0, budget.get("fetches_left", 0))][:3]
    return {"status": status, "reasons": obj.get("reasons", ""), "next_queries": next_queries, "choose_from_urls": choose}

@app.post("/api/report")
async def api_report(req: Request):
    body = await req.json()
    name = (body.get("name") or "").strip()
    if not name:
        return JSONResponse({"error": "Missing name"}, status_code=400)
    key = os.getenv("GOOGLE_CSE_KEY")
    cx = os.getenv("GOOGLE_CSE_CX")
    if not key or not cx:
        return JSONResponse({"error": "Missing GOOGLE_CSE_KEY or GOOGLE_CSE_CX"}, status_code=500)

    stats: Dict[str, int] = {"llm_calls": 0}

    # Budgets (slightly larger)
    queries_left = 2
    fetches_left = 5

    async with httpx.AsyncClient() as client:
        # Initial SERP queries
        serp_results: List[Dict[str, Any]] = []
        queries = [q.format(name=name) for q in MIN_QUERIES]
        for q in queries:
            items = await cse_search(client, key, cx, q)
            serp_results.extend(items or [])
        # Build candidates
        candidates: List[Dict[str, str]] = []
        for it in serp_results:
            u = it.get("link")
            if not u or any(dom in u for dom in BLOCKED_DOMAINS):
                continue
            candidates.append({
                "title": it.get("title", ""),
                "url": u,
                "snippet": it.get("snippet", ""),
            })
        # Select diverse high-signal URLs to fetch
        initial_fetch_urls = rank_and_select_candidates(candidates, max_urls=10)
        pages = await asyncio.gather(*[fetch_page(client, u) for u in initial_fetch_urls])
        facts = extract_basic_facts(pages, name)
        facts["evidence"] = facts.get("evidence", [])[:8]

        fetched_ok = sum(1 for p in pages if p.get("ok"))
        serp_considered = len(candidates)

        # Controller loop up to 2 iterations total (1 already done implicitly)
        loops = 0
        while loops < 2:
            budget = {"queries_left": queries_left, "fetches_left": fetches_left, "seconds_left": 10}
            decision = await controller_decide(name, facts.get("evidence", []), candidates, budget, stats)
            if decision.get("status") != "continue":
                break
            # Run extra queries if suggested and budget allows
            used_q = 0
            for q in (decision.get("next_queries") or [])[:queries_left]:
                try:
                    extra_items = await cse_search(client, key, cx, q)
                    for it in extra_items:
                        u = it.get("link")
                        if not u or any(dom in u for dom in BLOCKED_DOMAINS):
                            continue
                        if all(c.get("url") != u for c in candidates):
                            candidates.append({
                                "title": it.get("title", ""),
                                "url": u,
                                "snippet": it.get("snippet", ""),
                            })
                    serp_considered = len(candidates)
                except Exception:
                    pass
                used_q += 1
            queries_left = max(0, queries_left - used_q)
            # Choose candidate URLs to fetch
            choices = decision.get("choose_from_urls") or []
            chosen_urls = []
            for idx in choices:
                if 0 <= idx < len(candidates):
                    u = candidates[idx].get("url")
                    if u and u not in initial_fetch_urls and not any(dom in u for dom in BLOCKED_DOMAINS):
                        chosen_urls.append(u)
            # If controller didn't pick, fall back to ranked leftovers
            if not chosen_urls and fetches_left > 0:
                ranked_urls = rank_and_select_candidates(candidates, max_urls=len(candidates))
                for u in ranked_urls:
                    if u not in initial_fetch_urls and len(chosen_urls) < fetches_left:
                        chosen_urls.append(u)
            chosen_urls = chosen_urls[:fetches_left]
            if not chosen_urls:
                break
            more_pages = await asyncio.gather(*[fetch_page(client, u) for u in chosen_urls])
            more_facts = extract_basic_facts(more_pages, name)
            facts["evidence"].extend(more_facts.get("evidence", []))
            facts["evidence"] = facts.get("evidence", [])[:10]
            fetched_ok += sum(1 for p in more_pages if p.get("ok"))
            fetches_left = max(0, fetches_left - len(chosen_urls))
            loops += 1

    summary = await summarize_with_gemini(name, facts, stats)
    footer = f"\n\n--\nLLM calls: {stats.get('llm_calls', 0)} | SERP results considered: {serp_considered} | Pages fetched: {fetched_ok}"
    return PlainTextResponse(summary + footer)
