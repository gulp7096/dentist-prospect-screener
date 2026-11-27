#!/usr/bin/env python3
"""Check local service business websites for three problems.

The three problems:
1. No contact or quote form a visitor can fill in.
2. Dead links on the homepage (404s, server errors, unreachable).
3. No click-to-call link (an href that starts with tel:).

Each finding carries evidence: the page checked and what was missing
or dead. Checks that could not run are labeled unverified. Nothing
here contacts a business. The script only reads public pages.

Usage:
    python site_check.py [--sites sites.txt] [--out results-YYYY-MM-DD.md]

Pages are rendered with Playwright first, because many of these sites
build their forms with JavaScript. If the browser cannot load a site,
the script falls back to a plain HTML fetch and marks the rendered
checks unverified.
"""

from __future__ import annotations

import argparse
import json
import re
import socket
import subprocess
import sys
import time
from datetime import date, datetime
from zoneinfo import ZoneInfo
from pathlib import Path
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]  # ~/freelance-engine
RELAY_URL = "http://127.0.0.1:18082"
RELAY_PORT = 18082
RELAY_LOG = ROOT / "relay_proxy.log"
USER_AGENT = "MileHighWebPlug-SiteCheck/1.0 (+https://milehighwebplug.xyz)"
MAX_LINKS_PER_SITE = 25
LINK_DELAY = 0.3  # seconds between link checks, keeps requests polite
SITE_DELAY = 1.0  # seconds between sites
CONTACT_WORDS = re.compile(
    r"contact|quote|estimate|request|schedule|book|inspection|appointment",
    re.IGNORECASE,
)


def ensure_relay() -> None:
    """Start relay_proxy.py in the background if nothing is listening."""
    sock = socket.socket()
    sock.settimeout(1)
    try:
        sock.connect(("127.0.0.1", RELAY_PORT))
        sock.close()
        return
    except OSError:
        pass
    log = open(RELAY_LOG, "ab")
    subprocess.Popen(
        [sys.executable, str(ROOT / "relay_proxy.py")],
        stdout=log,
        stderr=log,
        start_new_session=True,
    )
    for _ in range(30):
        time.sleep(0.5)
        sock = socket.socket()
        sock.settimeout(1)
        try:
            sock.connect(("127.0.0.1", RELAY_PORT))
            sock.close()
            return
        except OSError:
            continue
    raise RuntimeError(f"relay_proxy.py did not start on {RELAY_URL}")


def read_sites(path: Path) -> list[dict]:
    sites = []
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        name, _, url = line.partition("|")
        sites.append({"name": name.strip(), "url": url.strip()})
    return sites


def inspect_dom(page) -> dict:
    """Pull forms, contact links, tel links, and internal links from a page."""
    data = page.evaluate(
        """() => {
          const forms = [...document.querySelectorAll('form')].map(f => ({
            action: f.action || '',
            method: (f.method || 'get').toLowerCase(),
            fields: f.querySelectorAll('input, textarea, select').length,
            id: f.id || '',
            cls: (f.className || '').toString().slice(0, 80)
          }));
          const links = [...document.querySelectorAll('a[href]')].map(a => ({
            text: (a.innerText || a.textContent || '').trim().replace(/\\s+/g, ' ').slice(0, 80),
            href: a.href
          }));
          const buttons = [...document.querySelectorAll('button')].map(b => ({
            text: (b.innerText || b.textContent || '').trim().replace(/\\s+/g, ' ').slice(0, 80),
            href: ''
          }));
          return {forms, links, buttons, title: document.title || ''};
        }"""
    )
    return data


def inspect_html(html: str, base_url: str) -> dict:
    """Same extraction as inspect_dom, from raw HTML. Fallback path only."""
    soup = BeautifulSoup(html, "html.parser")
    forms = []
    for f in soup.find_all("form"):
        forms.append(
            {
                "action": urljoin(base_url, f.get("action") or ""),
                "method": (f.get("method") or "get").lower(),
                "fields": len(f.find_all(["input", "textarea", "select"])),
                "id": f.get("id") or "",
                "cls": " ".join(f.get("class") or [])[:80],
            }
        )
    links = []
    for a in soup.find_all("a", href=True):
        links.append(
            {
                "text": " ".join(a.get_text(" ").split())[:80],
                "href": urljoin(base_url, a["href"]),
            }
        )
    buttons = [
        {"text": " ".join(b.get_text(" ").split())[:80], "href": ""}
        for b in soup.find_all("button")
    ]
    title = soup.title.get_text(strip=True) if soup.title else ""
    return {"forms": forms, "links": links, "buttons": buttons, "title": title}


def summarize_page(data: dict, page_url: str) -> dict:
    host = urlparse(page_url).netloc
    real_forms = [f for f in data["forms"] if f["fields"] > 0]
    contact_items = []
    for item in data["links"] + data["buttons"]:
        if CONTACT_WORDS.search(item["text"] or "") or CONTACT_WORDS.search(
            item["href"] or ""
        ):
            contact_items.append(item)
    tel_links = [l for l in data["links"] if l["href"].lower().startswith("tel:")]
    internal = []
    seen = set()
    for l in data["links"]:
        href = l["href"].split("#")[0]
        if not href or href in seen:
            continue
        seen.add(href)
        parsed = urlparse(href)
        if parsed.scheme in ("http", "https") and parsed.netloc == host:
            internal.append({"text": l["text"], "href": href})
    return {
        "url": page_url,
        "title": data["title"],
        "forms": real_forms,
        "contact_items": contact_items[:10],
        "tel_links": tel_links,
        "internal_links": internal,
    }


def check_link(url: str) -> dict:
    """One polite request per link. Records the status code or the error."""
    headers = {"User-Agent": USER_AGENT}
    try:
        resp = requests.head(url, headers=headers, timeout=10, allow_redirects=True)
        if resp.status_code in (403, 405, 501):
            resp = requests.get(
                url, headers=headers, timeout=10, allow_redirects=True, stream=True
            )
            resp.close()
        return {"url": url, "status": resp.status_code, "error": None}
    except requests.RequestException as exc:
        return {"url": url, "status": None, "error": type(exc).__name__}


def load_page(page, url: str) -> None:
    """Navigate and give the page time to render.

    Uses commit so a slow subresource cannot fail the whole load, then
    waits for the DOM on a best-effort basis.
    """
    page.goto(url, wait_until="commit", timeout=45000)
    try:
        page.wait_for_load_state("domcontentloaded", timeout=15000)
    except Exception:
        pass
    page.wait_for_timeout(3500)


def pick_contact_link(home: dict, current_url: str) -> str | None:
    """Choose the most contact-like internal link from the homepage.

    Prefers hrefs that contain contact, then quote or schedule words,
    then the first contact-word match in page order.
    """
    host = urlparse(current_url).netloc
    candidates = []
    for item in home["contact_items"]:
        href = item["href"]
        if not href or urlparse(href).netloc != host:
            continue
        if href.rstrip("/") == current_url.rstrip("/"):
            continue
        candidates.append(href)
    if not candidates:
        return None
    for word in ("contact", "quote", "estimate", "schedule", "book", "request"):
        for href in candidates:
            if word in href.lower():
                return href
    return candidates[0]


def render_site(browser, url: str) -> tuple[dict, dict | None, str | None]:
    """Load the homepage, then one contact page if the homepage links to it.

    Returns (homepage summary, contact page summary or None, error or None).
    """
    context = browser.new_context(
        proxy={"server": RELAY_URL},
        ignore_https_errors=True,
        user_agent=USER_AGENT,
    )
    page = context.new_page()
    try:
        load_page(page, url)
        home = summarize_page(inspect_dom(page), page.url)
        contact = None
        href = pick_contact_link(home, page.url)
        if href:
            last_error = None
            for _ in range(2):
                try:
                    load_page(page, href)
                    contact = summarize_page(inspect_dom(page), page.url)
                    last_error = None
                    break
                except Exception as exc:
                    last_error = exc
            if last_error is not None:
                contact = {"url": href, "load_failed": True}
        return home, contact, None
    except Exception as exc:
        return {}, None, f"{type(exc).__name__}: {exc}"
    finally:
        context.close()


def fetch_site(url: str) -> tuple[dict, dict | None, str | None]:
    """Fallback when the browser cannot load the site. Raw HTML only."""
    headers = {"User-Agent": USER_AGENT}
    try:
        resp = requests.get(url, headers=headers, timeout=15, allow_redirects=True)
        home = summarize_page(inspect_html(resp.text, resp.url), resp.url)
        contact = None
        href = pick_contact_link(home, resp.url)
        if href:
            try:
                cresp = requests.get(
                    href, headers=headers, timeout=15, allow_redirects=True
                )
                contact = summarize_page(
                    inspect_html(cresp.text, cresp.url), cresp.url
                )
            except requests.RequestException:
                contact = {"url": href, "load_failed": True}
        return home, contact, None
    except requests.RequestException as exc:
        return {}, None, f"{type(exc).__name__}: {exc}"


def merge_pages(a: dict | None, b: dict | None) -> dict | None:
    """Union the evidence from two reads of the same page.

    A problem counts as missing only when neither read found it. This
    guards against empty-shell renders and bot walls producing false
    findings, and against raw HTML missing JavaScript-built forms.
    """
    good = [p for p in (a, b) if p and not p.get("load_failed")]
    if not good:
        return a or b
    if len(good) == 1:
        return good[0]
    merged = dict(good[0])
    for key in ("forms", "contact_items", "tel_links", "internal_links"):
        seen = set()
        combined = []
        for page in good:
            for item in page[key]:
                marker = json.dumps(item, sort_keys=True)
                if marker not in seen:
                    seen.add(marker)
                    combined.append(item)
        merged[key] = combined
    return merged


def judge(site: dict, home: dict, contact: dict | None, rendered: bool) -> dict:
    """Turn page summaries into problems with evidence."""
    problems = []
    notes = []
    pages = [p for p in (home, contact) if p and not p.get("load_failed")]

    if contact and contact.get("load_failed"):
        problems.append(
            {
                "kind": "dead_link",
                "evidence": f"Contact page linked from the homepage failed to load: {contact['url']}",
            }
        )

    all_forms = [f for p in pages for f in p["forms"]]
    all_contact = [c for p in pages for c in p["contact_items"]]
    all_tel = [t for p in pages for t in p["tel_links"]]

    if not all_forms:
        checked = ", ".join(p["url"] for p in pages)
        if rendered:
            problems.append(
                {
                    "kind": "missing_form",
                    "evidence": f"No form with input fields found in the rendered page or the raw HTML of: {checked}",
                }
            )
        else:
            notes.append(
                f"Form check unverified: the browser could not load the site, "
                f"so only raw HTML was read and no form was found in it: {checked}"
            )
    if all_forms:
        notes.append(
            "Form found: "
            + "; ".join(
                f"{f['fields']} fields, action {f['action'] or '(same page)'}"
                for f in all_forms[:3]
            )
        )
    if all_contact:
        notes.append(
            "Contact or quote entry points seen: "
            + "; ".join(
                f"\"{c['text']}\" -> {c['href']}" if c["href"] else f"\"{c['text']}\" (button)"
                for c in all_contact[:4]
            )
        )
    else:
        notes.append("No contact, quote, or schedule link or button text seen.")

    if not all_tel:
        checked = ", ".join(p["url"] for p in pages)
        problems.append(
            {
                "kind": "no_click_to_call",
                "evidence": f"No tel: link found on: {checked}",
            }
        )
    else:
        notes.append(
            "Click-to-call found: " + ", ".join(sorted({t["href"] for t in all_tel})[:3])
        )

    return {"problems": problems, "notes": notes}


def check_dead_links(home: dict) -> tuple[list[dict], list[dict]]:
    """Check up to MAX_LINKS_PER_SITE internal homepage links."""
    dead = []
    blocked = []
    for link in home["internal_links"][:MAX_LINKS_PER_SITE]:
        result = check_link(link["href"])
        result["text"] = link["text"]
        status = result["status"]
        if status is None:
            dead.append(result)
        elif status == 403:
            blocked.append(result)
        elif status >= 400:
            dead.append(result)
        time.sleep(LINK_DELAY)
    return dead, blocked


def run(sites_path: Path, out_path: Path, json_path: Path) -> dict:
    from playwright.sync_api import sync_playwright

    sites = read_sites(sites_path)
    ensure_relay()
    results = []

    with sync_playwright() as pw:
        browser = pw.chromium.launch(
            headless=True, args=["--ignore-certificate-errors"]
        )
        for site in sites:
            print(f"Checking {site['name']} ({site['url']})", flush=True)
            home, contact, error = render_site(browser, site["url"])
            rendered = True
            if error:
                print(f"  Browser failed ({error}). Falling back to raw HTML.")
                home, contact, error = fetch_site(site["url"])
                rendered = False
            else:
                raw_home, raw_contact, raw_error = fetch_site(site["url"])
                if not raw_error:
                    home = merge_pages(home, raw_home)
                    contact = merge_pages(contact, raw_contact)
            if error or not home:
                results.append(
                    {
                        "name": site["name"],
                        "url": site["url"],
                        "load_error": error or "no page data",
                        "problems": [],
                        "notes": [],
                        "dead_links": [],
                        "blocked_links": [],
                    }
                )
                time.sleep(SITE_DELAY)
                continue
            verdict = judge(site, home, contact, rendered)
            dead, blocked = check_dead_links(home)
            for d in dead:
                verdict["problems"].append(
                    {
                        "kind": "dead_link",
                        "evidence": (
                            f"Homepage link \"{d['text']}\" -> {d['url']} "
                            f"returned {d['status'] if d['status'] else d['error']}"
                        ),
                    }
                )
            if blocked:
                verdict["notes"].append(
                    f"{len(blocked)} homepage link(s) returned 403 to the checker. "
                    "That can be bot blocking rather than a dead page, so those are unverified: "
                    + ", ".join(b["url"] for b in blocked[:3])
                )
            results.append(
                {
                    "name": site["name"],
                    "url": site["url"],
                    "rendered": rendered,
                    "homepage": home["url"],
                    "contact_page": contact["url"] if contact else None,
                    "problems": verdict["problems"],
                    "notes": verdict["notes"],
                    "dead_links": dead,
                    "blocked_links": blocked,
                }
            )
            time.sleep(SITE_DELAY)
        browser.close()

    write_report(results, out_path)
    json_path.write_text(json.dumps(results, indent=1))
    return {"sites": len(results), "with_problems": sum(1 for r in results if r["problems"])}


def today_local() -> str:
    return datetime.now(ZoneInfo("America/Denver")).date().isoformat()


def write_report(results: list[dict], out_path: Path) -> None:
    lines = []
    lines.append(f"# Site check results, {today_local()}")
    lines.append("")
    lines.append(
        "Read-only checks of public pages. Each problem lists the page checked "
        "and what was missing or dead. Items marked unverified could not be "
        "confirmed and should not be quoted to a business as fact."
    )
    lines.append("")
    problem_sites = [r for r in results if r["problems"]]
    clean_sites = [r for r in results if not r["problems"] and not r.get("load_error")]
    failed_sites = [r for r in results if r.get("load_error")]

    lines.append(f"Sites checked: {len(results)}. With at least one verified problem: {len(problem_sites)}.")
    lines.append("")
    lines.append("## Sites with problems")
    lines.append("")
    for r in problem_sites:
        lines.append(f"### {r['name']}")
        lines.append("")
        lines.append(f"Homepage checked: {r['homepage']}")
        if r.get("contact_page"):
            lines.append(f"Contact page checked: {r['contact_page']}")
        lines.append("")
        for p in r["problems"]:
            label = {
                "missing_form": "Missing contact or quote form",
                "dead_link": "Dead link",
                "no_click_to_call": "No click-to-call",
            }[p["kind"]]
            lines.append(f"- {label}: {p['evidence']}")
        for n in r["notes"]:
            lines.append(f"- Note: {n}")
        lines.append("")

    lines.append("## Sites with no verified problem")
    lines.append("")
    for r in clean_sites:
        lines.append(f"### {r['name']}")
        lines.append("")
        lines.append(f"Homepage checked: {r['homepage']}")
        if r.get("contact_page"):
            lines.append(f"Contact page checked: {r['contact_page']}")
        lines.append("")
        for n in r["notes"]:
            lines.append(f"- Note: {n}")
        lines.append("")

    if failed_sites:
        lines.append("## Sites that could not be checked")
        lines.append("")
        for r in failed_sites:
            lines.append(f"- {r['name']} ({r['url']}): {r['load_error']}")
        lines.append("")

    out_path.write_text("\n".join(lines))


def main() -> int:
    parser = argparse.ArgumentParser(description="Check service business sites for missing forms, dead links, and missing click-to-call.")
    parser.add_argument("--sites", default=str(HERE / "sites.txt"))
    parser.add_argument("--out", default=str(HERE / f"results-{today_local()}.md"))
    parser.add_argument("--json", default=str(HERE / "results.json"))
    args = parser.parse_args()
    summary = run(Path(args.sites), Path(args.out), Path(args.json))
    print(f"Done. Sites checked: {summary['sites']}. With problems: {summary['with_problems']}.")
    print(f"Report: {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
