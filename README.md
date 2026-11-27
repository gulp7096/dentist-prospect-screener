# Dentist prospect screener

A Python screener that reads public dentist websites and scores visible defects a visitor would hit. Built for prospecting: it reads a list of practices, checks each site against a fixed rule set, and consolidates the results into one ranked list.

## What it does

For each practice it checks the public homepage and records:

| Defect | Points |
| --- | --- |
| No website | 10 |
| Dead site (homepage fails to load everywhere tried) | 9 |
| Placeholder text (lorem ipsum, coming soon, default WordPress) | 8 |
| No HTTPS (final URL after redirects is still http) | 6 |
| No contact email (no mailto and no form with fields) | 6 |
| No mobile viewport (`<meta name="viewport">` missing) | 5 |
| No tel: link | 4 |
| No booking path (book / schedule / appointment) | 4 |
| Slow load (plain fetch over 5 seconds) | 3 |
| Stale copyright (newest year 2023 or older) | 3 |

Checks that could not run are labeled unverified, never scored and never guessed. Nothing here contacts a business. Public pages only.

## How it runs

Plain fetch first, Playwright render second, Firecrawl only when both fail. One script, `dentist_screen.py`, does the scoring. It reuses the render helpers in `site_check.py`.

```bash
python dentist_screen.py [--practices practices.json] [--out results.json] [--sheet sheet.md]
```

Requirements: `requests`, `beautifulsoup4`, `playwright` (see `requirements.txt`).

Notes on the environment: the Playwright render goes through a local relay proxy when one is running and falls back to a plain fetch without it. The Firecrawl fallback needs the `fc` helper and a Firecrawl key; without them, that fallback is skipped and the check is labeled unverified.

## Results it produced

On a run of 67 dental practices in the Denver area, 52 were scored against the rule set and consolidated into a ranked list. Top scores: Mollner Dentistry 20, Orchid Dental 19, First Smiles 14, Peak Dental Care 14, Lakewood Dental de Colorado 13.

## Author

Cree (Chris) Butcher, Mile High Web Plug, Aurora, Colorado. Self-taught Python developer since 2017. More work at https://pages.milehighwebplug.xyz/ and https://dev.milehighwebplug.xyz/.
