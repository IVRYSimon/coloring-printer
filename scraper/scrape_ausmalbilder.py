"""
Ausmalbilder Scraper — malvorlagen-bilder.de
Downloads only PDF files, organized into category folders.

Usage:
    # Single category page (one page)
    python scrape_ausmalbilder.py --url https://www.malvorlagen-bilder.de/malvorlage-prinzessin.html

    # Follow pagination automatically (up to 10 pages)
    python scrape_ausmalbilder.py --url https://www.malvorlagen-bilder.de/malvorlage-tiere.html --pages 10

    # Follow ALL pages until none left (use carefully on large categories)
    python scrape_ausmalbilder.py --url https://www.malvorlagen-bilder.de/malvorlage-tiere.html --all

    # Custom output directory
    python scrape_ausmalbilder.py --url ... --out D:/ausmalbilder --pages 5

Requirements:
    pip install requests beautifulsoup4
"""

import argparse
import time
from pathlib import Path
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup

BASE_URL = "https://www.malvorlagen-bilder.de"
HEADERS  = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/120.0.0.0 Safari/537.36"
    )
}
DELAY = 1.0  # seconds between requests (be polite)


# ---------------------------------------------------------------------------
# HTTP helper
# ---------------------------------------------------------------------------

def get(session: requests.Session, url: str) -> requests.Response | None:
    try:
        r = session.get(url, headers=HEADERS, timeout=15)
        r.raise_for_status()
        return r
    except Exception as e:
        print(f"  [!] Failed: {url} — {e}")
        return None


# ---------------------------------------------------------------------------
# Parsing helpers
# ---------------------------------------------------------------------------

def find_detail_links(soup: BeautifulSoup, page_url: str) -> list[str]:
    """
    Find links to individual coloring page detail pages.
    Content links live inside <div class='link_two clearfix'>,
    navigation links live inside <ul class='navigation'> — we skip those.
    """
    links = []
    seen  = set()
    for div in soup.find_all("div", class_="link_two"):
        a = div.find("a", href=True)
        if not a:
            continue
        href = urljoin(page_url, a["href"])
        if href not in seen and href.endswith(".html"):
            links.append(href)
            seen.add(href)
    return links


def find_pdf_link(soup: BeautifulSoup, page_url: str) -> str | None:
    """Find the PDF download link on a detail page."""
    for a in soup.find_all("a", href=True):
        if a["href"].lower().endswith(".pdf"):
            return urljoin(page_url, a["href"])
    return None


def find_next_page(soup: BeautifulSoup, current_url: str) -> str | None:
    """
    Detect pagination and return the URL of the next page, or None.

    Supports common patterns:
      - <a rel="next"> (most reliable)
      - <a class="next"> / <a class="next-page">
      - Links with text 'Nächste', '›', '>>', '»', 'Next'
    """
    NEXT_TEXTS = {"nächste", "next", "›", "»", ">>", ">"}

    # 1) Explicit rel="next"
    tag = soup.find("a", rel="next")
    if tag and tag.get("href"):
        return urljoin(current_url, tag["href"])

    # 2) class="next" / "next-page" / "nextpostslink"
    for cls in ("next", "next-page", "nextpostslink"):
        tag = soup.find("a", class_=lambda c: c and cls in c.lower())
        if tag and tag.get("href"):
            return urljoin(current_url, tag["href"])

    # 3) Text match inside pagination containers
    pagination = soup.find(
        lambda t: t.name in ("nav", "div", "ul")
        and any(
            kw in " ".join(t.get("class", [])).lower()
            for kw in ("paginat", "page-nav", "wp-pagenavi", "navigation")
        )
    )
    search_root = pagination if pagination else soup

    for a in search_root.find_all("a", href=True):
        if a.get_text(strip=True).lower() in NEXT_TEXTS:
            return urljoin(current_url, a["href"])

    return None


def category_from_pdf_url(pdf_url: str) -> str:
    """Extract category from PDF path: malvorlage/prinzessin/file.pdf → Prinzessin"""
    parts = urlparse(pdf_url).path.strip("/").split("/")
    if len(parts) >= 2:
        return parts[-2].replace("-", " ").title()
    return "Allgemein"


# ---------------------------------------------------------------------------
# Core scraping logic
# ---------------------------------------------------------------------------

def scrape_listing_page(
    session:    requests.Session,
    page_url:   str,
    out_dir:    Path,
    page_num:   int,
    downloaded: list,
    skipped:    list,
) -> str | None:
    """
    Scrape one listing page. Downloads all PDFs found on it.
    Returns the URL of the next pagination page, or None if done.
    """
    print(f"\n[*] Listing page {page_num}: {page_url}")
    r = get(session, page_url)
    if not r:
        print("[!] Could not load page, stopping.")
        return None

    soup         = BeautifulSoup(r.text, "html.parser")
    detail_links = find_detail_links(soup, page_url)
    print(f"    Found {len(detail_links)} detail links")

    if not detail_links:
        print("    No links found — end of content or unsupported page structure.")
        return None

    for i, detail_url in enumerate(detail_links, 1):
        time.sleep(DELAY)
        dr = get(session, detail_url)
        if not dr:
            skipped.append(detail_url)
            continue

        detail_soup = BeautifulSoup(dr.text, "html.parser")
        pdf_url     = find_pdf_link(detail_soup, detail_url)

        if not pdf_url:
            print(f"  [{i}/{len(detail_links)}] No PDF: {detail_url}")
            skipped.append(detail_url)
            continue

        category = category_from_pdf_url(pdf_url)
        filename = Path(urlparse(pdf_url).path).name
        dest     = out_dir / category / filename

        if dest.exists():
            print(f"  [{i}/{len(detail_links)}] Already exists: {category}/{filename}")
            skipped.append(detail_url)
            continue

        dest.parent.mkdir(parents=True, exist_ok=True)
        time.sleep(DELAY)
        pdf_r = get(session, pdf_url)
        if not pdf_r:
            skipped.append(detail_url)
            continue

        dest.write_bytes(pdf_r.content)
        print(f"  [{i}/{len(detail_links)}] Downloaded: {category}/{filename}")
        downloaded.append(str(dest))

    return find_next_page(soup, page_url)


def scrape(start_url: str, out_dir: Path, max_pages: int = 1):
    """
    Scrape listing pages starting from `start_url`.
    max_pages=1  → only the start page (original behaviour)
    max_pages=N  → follow up to N pages of pagination
    max_pages=0  → follow all pages until none found
    """
    session     = requests.Session()
    downloaded  = []
    skipped     = []
    current_url = start_url
    page_num    = 1

    while current_url:
        next_url = scrape_listing_page(
            session, current_url, out_dir, page_num, downloaded, skipped
        )

        if max_pages > 0 and page_num >= max_pages:
            if next_url:
                print(f"\n[*] Page limit ({max_pages}) reached. Use --pages or --all for more.")
            break

        if not next_url:
            break

        page_num   += 1
        current_url = next_url
        time.sleep(DELAY)

    # Summary
    print(f"\n{'='*50}")
    print(f"[OK] Done — {len(downloaded)} downloaded, {len(skipped)} skipped")
    print(f"     Scraped {page_num} listing page(s)")

    pdfs = list(out_dir.rglob("*.pdf"))
    if pdfs:
        print(f"\n  Output: {out_dir}")
        for cat in sorted({p.parent.name for p in pdfs}):
            count = sum(1 for p in pdfs if p.parent.name == cat)
            print(f"    {cat}/  ({count} PDFs)")


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Download Ausmalbilder PDFs from malvorlagen-bilder.de",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    parser.add_argument("--url",   required=True,
                        help="Category page URL to start from")
    parser.add_argument("--out",   default="./ausmalbilder",
                        help="Output directory (default: ./ausmalbilder)")
    parser.add_argument("--pages", type=int, default=1,
                        help="Max listing pages to follow (default: 1). Ignored when --all is set.")
    parser.add_argument("--all",   action="store_true",
                        help="Follow all pagination pages until none found (overrides --pages)")
    args = parser.parse_args()

    max_p = 0 if args.all else args.pages

    print(f"[*] Starting: {args.url}")
    print(f"[*] Pages   : {'unlimited' if max_p == 0 else max_p}")
    print(f"[*] Output  : {args.out}")

    scrape(start_url=args.url, out_dir=Path(args.out), max_pages=max_p)
