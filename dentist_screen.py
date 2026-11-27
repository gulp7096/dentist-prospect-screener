#!/usr/bin/env python3
"""Dentist prospect screener for Mile High Web Plug.

Reads public dentist websites and scores visible defects a visitor would hit.
Reuses the Playwright/render helpers from ../site-check/site_check.py.
Plain fetch first, Playwright render second, Firecrawl only when both fail.

Scoring (points per defect):
  no website          10    no website URL in the listing
  dead site            9    homepage fails to load everywhere tried
  placeholder text     8    lorem ipsum, coming soon, default WordPress, etc.
  no HTTPS             6    final URL after redirects is still http
  no contact email     6    no mailto email and no form with fields found
  no mobile viewport   5    no <meta name="viewport">
  no tel link          4    no tel: link
  no booking           4    no book/schedule/appointment path
  slow load            3    plain fetch took over 5 seconds
  stale copyright      3    newest copyright year is 2023 or older

Checks that could not run are labeled unverified, never scored and never
guessed. Nothing here contacts a business. Public pages only.

Usage:
    ~/freelance-engine/.venv/bin/python dentist_screen.py
        [--practices practices.json] [--out results.json] [--sheet sheet.md]
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]  # ~/freelance-engine
SITE_CHECK = ROOT / "projects" / "site-check"
sys.path.insert(0, str(SITE_CHECK))
import site_check as sc  # noqa: E402

sys.path.insert(0, str(Path.home() / "workspace/custom-connectors/custom.firecrawl/bin"))

USER_AGENT = sc.USER_AGENT
SITE_DELAY = 1.2  # seconds between sites, keeps requests polite
SLOW_SECONDS = 5.0
CURRENT_YEAR = 2026
STALE_YEAR = 2023

PLACEHOLDER = re.compile(
    r"lorem ipsum|coming soon|under construction|just another wordpress"
    r"|hello world|this domain is for sale|default website|website coming soon"
    r"|site is under construction|placeholder text",
    re.IGNORECASE,
)
COPYRIGHT = re.compile(
    r"(?:©|copyright|\(c\))\s*(?:19|20)\d\d(?:\s*[-–]\s*((?:19|20)\d\d))?",
    re.IGNORECASE,
)
EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
BOOKING_WORDS = re.compile(
    r"book|schedule|appointment|request an appointment|online booking",
    re.IGNORECASE,
)
BOOKING_DOMAINS = (
    "zocdoc", "localmed", "nexhealth", "opencare", "carecru", "tebra",
    "solutionreach", "demandforce", "lighthouse360", "sesame", "weave",
    "dentrix", "patterson", "modmed", "revenuewell", "dentalintel",
)
CONTACT_WORDS = sc.CONTACT_WORDS


def analyze_raw(html: str, base_url: str) -> dict:
    """Viewport, placeholder text, copyright, emails, tel, forms, booking."""
    soup = BeautifulSoup(html, "html.parser")
    text = soup.get_text(" ")
    text = " ".join(text.split())
    viewport = soup.find("meta", attrs={"name": re.compile(r"viewport", re.I)}) is not None
    placeholder = PLACEHOLDER.search(text)
    years = []
    for m in COPYRIGHT.finditer(text):
        years.append(int(m.group(0)[-4:]) if m.group(1) else int(re.search(r"(?:19|20)\d\d", m.group(0)).group(0)))
    emails = set()
    for a in soup.find_all("a", href=True):
        href = a["href"]
        if href.lower().startswith("mailto:"):
            addr = href[7:].split("?")[0].strip()
            if EMAIL_RE.fullmatch(addr) and "example." not in addr:
                emails.add(addr.lower())
    for m in EMAIL_RE.finditer(text):
        addr = m.group(0).lower()
        if "example." not in addr and "wix" not in addr and "wordpress" not in addr:
            emails.add(addr)
    tel = [a["href"] for a in soup.find_all("a", href=True)
           if a["href"].lower().startswith("tel:")]
    forms = [f for f in soup.find_all("form")
             if len(f.find_all(["input", "textarea", "select"])) > 0]
    booking = False
    booking_evidence = ""
    for a in soup.find_all("a", href=True):
        label = (a.get_text(" ") + " " + a["href"]).strip()
        if BOOKING_WORDS.search(label) or any(d in a["href"].lower() for d in BOOKING_DOMAINS):
            booking = True
            booking_evidence = label[:100]
            break
    if not booking:
        for b in soup.find_all("button"):
            if BOOKING_WORDS.search(b.get_text(" ")):
                booking = True
                booking_evidence = b.get_text(" ").strip()[:100]
                break
    contact_href = None
    booking_href = None
    for a in soup.find_all("a", href=True):
        href = urljoin(base_url, a["href"])
        if urlparse(href).netloc != urlparse(base_url).netloc:
            continue
        label = (a.get_text(" ") + " " + a["href"]).lower()
        if contact_href is None and "contact" in label:
            contact_href = href
        if booking_href is None and BOOKING_WORDS.search(label):
            booking_href = href
    return {
        "viewport": viewport,
        "placeholder": placeholder.group(0) if placeholder else None,
        "copyright_max": max(years) if years else None,
        "emails": sorted(emails),
        "tel": tel,
        "forms": len(forms),
        "booking": booking,
        "booking_evidence": booking_evidence,
        "contact_href": contact_href,
        "booking_href": booking_href,
        "title": soup.title.get_text(strip=True) if soup.title else "",
    }


def render_text(page) -> dict:
    """Rendered-side text evidence: viewport, visible text, mailto, tel."""
    data = page.evaluate(
        """() => {
          const text = document.body ? document.body.innerText : '';
          const mails = [...document.querySelectorAll('a[href^="mailto:"]')]
            .map(a => a.getAttribute('href').slice(7).split('?')[0]);
          const tels = [...document.querySelectorAll('a[href^="tel:"]')]
            .map(a => a.getAttribute('href'));
          return {
            text: (text || '').slice(0, 30000),
            viewport: !!document.querySelector('meta[name="viewport"]'),
            mails, tels, title: document.title || ''
          };
        }"""
    )
    return data


def pick_booking_link(home: dict, current_url: str) -> str | None:
    """First internal link whose text or href promises booking/scheduling."""
    host = urlparse(current_url).netloc
    for item in home["contact_items"]:
        href = item["href"]
        if not href or urlparse(href).netloc != host:
            continue
        if href.rstrip("/") == current_url.rstrip("/"):
            continue
        if BOOKING_WORDS.search((item.get("text") or "") + " " + href):
            return href
    return None


def render_site_full(browser, url: str):
    """Render homepage + contact page + booking page if linked.

    Returns (home summary, [extra page summaries], home text, [extra texts], error).
    """
    context = browser.new_context(
        proxy={"server": sc.RELAY_URL},
        ignore_https_errors=True,
        user_agent=USER_AGENT,
    )
    page = context.new_page()
    try:
        sc.load_page(page, url)
        home_dom = sc.inspect_dom(page)
        home_txt = render_text(page)
        home = sc.summarize_page(home_dom, page.url)
        extras = []
        extra_txts = []
        seen = set()
        for href in (sc.pick_contact_link(home, page.url),
                     pick_booking_link(home, page.url)):
            if not href or href in seen:
                continue
            seen.add(href)
            try:
                sc.load_page(page, href)
                cdom = sc.inspect_dom(page)
                extras.append(sc.summarize_page(cdom, page.url))
                extra_txts.append(render_text(page))
            except Exception:
                extras.append({"url": href, "load_failed": True})
                extra_txts.append(None)
        return home, extras, home_txt, extra_txts, None
    except Exception as exc:
        return {}, [], None, [], f"{type(exc).__name__}: {exc}"
    finally:
        context.close()


def firecrawl_fallback(url: str) -> dict | None:
    """Last resort: ask Firecrawl whether the page loads at all."""
    try:
        import fc  # noqa: F401  (imported for its surrogate credential call)
        result = fc.call("/v2/scrape", {"url": url, "formats": ["markdown"]})
        data = result.get("data") or {}
        md = data.get("markdown") or ""
        meta = data.get("metadata") or {}
        return {
            "success": bool(result.get("success")),
            "status": meta.get("statusCode"),
            "markdown_chars": len(md),
            "markdown_head": md[:2000],
        }
    except Exception as exc:
        return {"success": False, "error": f"{type(exc).__name__}: {exc}"}


def check_site(browser, practice: dict) -> dict:
    """Run the checks for one practice. Returns defects, evidence, unverified."""
    url = practice["website"]
    name = practice["name"]
    defects = []  # (label, points, evidence)
    unverified = []
    emails = set()
    raw = None
    raw_time = None
    raw_error = None
    raw_status = None
    final_url = url

    headers = {"User-Agent": USER_AGENT}
    try:
        t0 = time.monotonic()
        resp = requests.get(url, headers=headers, timeout=15, allow_redirects=True)
        raw_time = time.monotonic() - t0
        raw_status = resp.status_code
        final_url = resp.url
        if resp.status_code >= 400:
            raw_error = f"HTTP {resp.status_code}"
        else:
            raw = analyze_raw(resp.text, resp.url)
    except requests.RequestException as exc:
        raw_error = f"{type(exc).__name__}: {exc}"

    rendered = None
    rendered_error = None
    # Always render as well as fetching raw: forms and booking widgets are
    # often built by JavaScript and invisible in raw HTML. A defect counts
    # only when neither read found the thing, same rule as site_check.py.
    home, extras, home_txt, extra_txts, rendered_error = render_site_full(browser, url)
    if not rendered_error and home:
        rendered = (home, extras, home_txt, extra_txts)

    if raw is None and rendered is None:
        # Both direct reads failed. Firecrawl decides dead vs blocked.
        fc_result = firecrawl_fallback(url)
        if fc_result and fc_result.get("success") and fc_result.get("status") in (200, None):
            unverified.append(
                "Page loads through Firecrawl but neither a direct fetch nor the "
                f"browser could read it (fetch error: {raw_error}; "
                f"browser error: {rendered_error}). Content checks unverified, "
                "not scored as a dead site."
            )
            return {
                "name": name, "url": url, "defects": [], "score": 0,
                "unverified": unverified, "emails": [],
                "contact_route": "SMS-only (phone only)",
            }
        defects.append(("dead site", 9,
                        f"Homepage failed to load by direct fetch ({raw_error}), "
                        f"browser render ({rendered_error}), and Firecrawl "
                        f"({fc_result})."))
        return {
            "name": name, "url": url, "defects": defects, "score": 9,
            "unverified": ["all content checks unverified: site did not load"],
            "emails": [], "contact_route": "SMS-only (phone only)",
        }

    # Merge evidence from the reads that worked.
    viewport = None
    placeholder = None
    copyright_max = None
    tel_found = False
    forms_found = 0
    booking_found = False
    booking_evidence = ""
    pages_checked = []
    if raw is not None:
        viewport = raw["viewport"]
        placeholder = raw["placeholder"]
        copyright_max = raw["copyright_max"]
        emails |= set(raw["emails"])
        tel_found = bool(raw["tel"])
        forms_found = raw["forms"]
        booking_found = raw["booking"]
        booking_evidence = raw["booking_evidence"]
        pages_checked.append(final_url)
        subpages = []
        for href in (raw.get("contact_href"), raw.get("booking_href")):
            if href and href not in subpages:
                subpages.append(href)
        for sub_href in subpages:
            try:
                cresp = requests.get(sub_href, headers=headers,
                                     timeout=15, allow_redirects=True)
                if cresp.status_code < 400:
                    craw = analyze_raw(cresp.text, cresp.url)
                    emails |= set(craw["emails"])
                    tel_found = tel_found or bool(craw["tel"])
                    forms_found += craw["forms"]
                    if craw["booking"]:
                        booking_found = True
                        booking_evidence = craw["booking_evidence"]
                    if craw["placeholder"] and not placeholder:
                        placeholder = craw["placeholder"]
                    if craw["copyright_max"] is not None:
                        copyright_max = max(
                            [c for c in (copyright_max, craw["copyright_max"]) if c is not None]
                        )
                    pages_checked.append(cresp.url)
            except requests.RequestException:
                pass
    if rendered is not None:
        home, extras, home_txt, extra_txts = rendered
        pages = [p for p in [home] + extras if p and not p.get("load_failed")]
        all_forms = [f for p in pages for f in p["forms"]]
        all_tel = [t for p in pages for t in p["tel_links"]]
        forms_found += len(all_forms)
        tel_found = tel_found or bool(all_tel)
        for p in pages:
            for item in p["contact_items"]:
                if BOOKING_WORDS.search((item.get("text") or "") + " " + (item.get("href") or "")):
                    booking_found = True
                    booking_evidence = (item.get("text") or item.get("href") or "")[:100]
        texts = []
        for txt in [home_txt] + extra_txts:
            if not txt:
                continue
            texts.append(txt)
            viewport = bool(viewport) or txt["viewport"]
            emails |= {m.split("?")[0].lower() for m in txt["mails"]
                       if EMAIL_RE.fullmatch(m.split("?")[0]) and "example." not in m}
            tel_found = tel_found or bool(txt["tels"])
        for txt in texts:
            body = txt["text"]
            if not placeholder:
                m = PLACEHOLDER.search(body)
                if m:
                    placeholder = m.group(0)
            for m in COPYRIGHT.finditer(body):
                year = int(m.group(1)) if m.group(1) else int(re.search(r"(?:19|20)\d\d", m.group(0)).group(0))
                copyright_max = max([c for c in (copyright_max, year) if c is not None])
        pages_checked.extend(p["url"] for p in pages)
        if home.get("url"):
            pages_checked.append(home["url"])

    # Score.
    if urlparse(final_url).scheme == "http":
        defects.append(("no HTTPS", 6,
                        f"Homepage loads over plain HTTP; final URL after redirects is {final_url}."))
    if placeholder:
        defects.append(("placeholder text", 8,
                        f"Visible placeholder text on the site: \"{placeholder}\"."))
    if viewport is False:
        defects.append(("no mobile viewport", 5,
                        "No <meta name=\"viewport\"> in the page; phones get the desktop layout."))
    elif viewport is None:
        unverified.append("mobile viewport check unverified: no readable page copy.")
    if not emails and forms_found == 0:
        defects.append(("no contact email/form", 6,
                        f"No mailto email and no form with input fields found on: {', '.join(dict.fromkeys(pages_checked))}."))
    elif not emails:
        pass  # form exists, email absent: not a defect by itself
    if not tel_found:
        defects.append(("no tel link", 4,
                        f"No tel: click-to-call link found on: {', '.join(dict.fromkeys(pages_checked))}."))
    if not booking_found:
        defects.append(("no booking", 4,
                        "No book, schedule, or appointment link, button, or form found on the homepage, contact page, or appointment page."))
    if raw_time is not None:
        if raw_time > SLOW_SECONDS:
            defects.append(("slow load", 3,
                            f"Homepage fetch took {raw_time:.1f} seconds."))
    else:
        unverified.append("load time unverified: plain fetch did not complete.")
    if copyright_max is not None:
        if copyright_max <= STALE_YEAR:
            defects.append(("stale copyright", 3,
                            f"Newest copyright year on the site is {copyright_max}."))
    else:
        unverified.append("copyright year unverified: no copyright line found on the pages read.")

    score = sum(points for _, points, _ in defects)
    email_list = sorted(emails)
    return {
        "name": name, "url": url, "defects": defects, "score": score,
        "unverified": unverified, "emails": email_list,
        "contact_route": "email" if email_list else "SMS-only (phone only)",
        "final_url": final_url, "load_seconds": raw_time,
    }


def write_sheet(results: list[dict], practices: list[dict], path: Path) -> None:
    from zoneinfo import ZoneInfo
    today = datetime.now(ZoneInfo("America/Denver")).strftime("%Y-%m-%d")
    lines = []
    lines.append(f"# Dentist prospects, scored — {today}")
    lines.append("")
    lines.append(
        "First batch: independent dental practices in Aurora, Denver, Lakewood, "
        "and Centennial, CO. Lists came from web search and Places listings; "
        "every defect below was confirmed by a direct fetch or a rendered page "
        "read on 2026-11-23. Items marked unverified could not be confirmed and "
        "are not scored. No business was contacted."
    )
    lines.append("")
    scored = sorted(
        [r for r in results if r.get("scored")],
        key=lambda r: (-r["score"], r["name"]),
    )
    lines.append(f"Practices pulled: {len(practices)}. Scored: {len(scored)}. "
                 f"Skipped (chain or institutional): {len(practices) - len(scored)}.")
    lines.append("")
    lines.append("## Scored, highest first")
    lines.append("")
    for r in scored:
        lines.append(f"### {r['name']} — {r['city']} — score {r['score']}")
        lines.append("")
        lines.append(f"Website: {r.get('url') or r.get('website') or 'none'}")
        lines.append(f"Phone: {r['phone']}")
        lines.append(f"Email: {r['emails'][0] if r['emails'] else 'none found'}")
        lines.append(f"Contact route: {r['contact_route']}")
        if r["defects"]:
            lines.append("Defects:")
            for label, points, evidence in r["defects"]:
                lines.append(f"- {label} ({points}): {evidence}")
        else:
            lines.append("Defects: none verified.")
        if r["unverified"]:
            for note in r["unverified"]:
                lines.append(f"- Unverified: {note}")
        if r.get("notes"):
            for note in r["notes"]:
                lines.append(f"- Note: {note}")
        lines.append("")
    skipped = [r for r in results if not r.get("scored")]
    if skipped:
        lines.append("## Skipped, not scored")
        lines.append("")
        for r in skipped:
            lines.append(f"- {r['name']} ({r['city']}): {r.get('skip')}")
        lines.append("")
    path.write_text("\n".join(lines))


def main() -> int:
    parser = argparse.ArgumentParser(description="Screen dentist websites for visible defects.")
    parser.add_argument("--practices", default=str(HERE / "practices.json"))
    parser.add_argument("--out", default=str(HERE / "results.json"))
    parser.add_argument("--sheet", default=str(
        Path.home() / "workspace/goals/mhwp-outreach-follow-up-cadence/files/Dentist-Prospects-Scored-2026-11-23.md"))
    args = parser.parse_args()
    practices = json.loads(Path(args.practices).read_text())

    from playwright.sync_api import sync_playwright

    sc.ensure_relay()
    results = []
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True, args=["--ignore-certificate-errors"])
        for p in practices:
            if p.get("skip"):
                print(f"Skipping {p['name']} ({p['skip']})", flush=True)
                results.append({**p, "scored": False})
                continue
            if not p.get("website"):
                print(f"{p['name']}: no website listed", flush=True)
                results.append({
                    **p, "scored": True,
                    "defects": [("no website", 10, "No website URL in the Places listing.")],
                    "score": 10,
                    "unverified": ["all site content checks unverified: no site exists to read"],
                    "emails": [], "contact_route": "SMS-only (phone only)",
                })
                time.sleep(SITE_DELAY)
                continue
            print(f"Checking {p['name']} ({p['website']})", flush=True)
            try:
                verdict = check_site(browser, p)
            except Exception as exc:
                verdict = {
                    "name": p["name"], "url": p["website"], "defects": [],
                    "score": 0,
                    "unverified": [f"checker error, not a site finding: {type(exc).__name__}: {exc}"],
                    "emails": [], "contact_route": "SMS-only (phone only)",
                }
            results.append({**p, "scored": True, **verdict})
            time.sleep(SITE_DELAY)
        browser.close()

    Path(args.out).write_text(json.dumps(results, indent=1))
    write_sheet(results, practices, Path(args.sheet))
    scored = [r for r in results if r.get("scored")]
    print(f"Done. Scored {len(scored)} of {len(practices)}. Sheet: {args.sheet}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
