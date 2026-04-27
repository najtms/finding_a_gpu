import argparse
import json
import os
import random
import re
import time
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit, urljoin

import requests
from bs4 import BeautifulSoup


START_URL = "https://olx.ba/pretraga?attr=&attr_encoded=1&q=RTX+3060+TI&category_id=154&models="
RESULTS_FILE = Path("olx_listings.json")
SEEN_FILE = Path("olx_seen_ids.json")
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "bs-BS,bs;q=0.9,en-US;q=0.8,en;q=0.7",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Connection": "keep-alive",
}


def extract_id(url: str) -> str | None:
    match = re.search(r"/artikal/(\d+)", url or "")
    return match.group(1) if match else None


def load_existing_ids(path: Path = SEEN_FILE) -> set[str]:
    if not path.exists():
        return set()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return set(map(str, data)) if isinstance(data, list) else set()
    except Exception:
        return set()


def save_results(results: list[dict], seen_ids: set[str], results_path: Path = RESULTS_FILE, seen_path: Path = SEEN_FILE) -> None:
    results_path.write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
    seen_path.write_text(json.dumps(sorted(seen_ids), ensure_ascii=False, indent=2), encoding="utf-8")


def sleep_between_requests(min_seconds: float = 2.0, max_seconds: float = 5.0) -> None:
    time.sleep(random.uniform(min_seconds, max_seconds))


def build_page_url(base_url: str, page: int) -> str:
    if page <= 1:
        return base_url
    parts = urlsplit(base_url)
    params = dict(parse_qsl(parts.query, keep_blank_values=True))
    params["page"] = str(page)
    params["models"] = "0"
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(params), parts.fragment))


def detect_internal_api(html: str, base_url: str) -> str | None:
    candidates = []
    for pattern in (r"/api/search/[^\"'\s<]+", r"/api/[^\"'\s<]+search[^\"'\s<]*", r"/ajax/[^\"'\s<]+search[^\"'\s<]*"):
        candidates.extend(re.findall(pattern, html, flags=re.I))
    for candidate in dict.fromkeys(candidates):
        if "filter" not in candidate.lower():
            return urljoin(base_url, candidate)
    return None


def fetch_page(session: requests.Session, url: str) -> str:
    sleep_between_requests()

    for attempt in range(3):
        try:
            response = session.get(url, headers=HEADERS, timeout=25)
            response.raise_for_status()
            html = response.text

            api_url = detect_internal_api(html, url)
            if api_url and api_url != url:
                api_response = session.get(api_url, headers=HEADERS, timeout=25)
                api_response.raise_for_status()
                return api_response.text

            return html

        except requests.RequestException as e:
            print(f"Retry {attempt+1}/3 failed: {e}")
            time.sleep(2)

    raise Exception("Failed to fetch page after retries")


def parse_price(text: str) -> int | None:
    matches = re.findall(r"(\d[\d .]*?(?:[,.]\d{1,2})?)\s*(?:KM|BAM)", text)
    if not matches:
        return None
    raw = matches[-1].replace(" ", "").replace(".", "").replace(",", ".")
    try:
        return int(float(raw))
    except ValueError:
        return None


def detect_item_type(lines: list[str]) -> str | None:
    for line in lines:
        lowered = line.strip().lower()
        if lowered == "novo":
            return "Novo"
        if lowered in {"koristeno", "korišteno", "polovno"}:
            return "Koristeno"
    return None


def normalize_posted(text: str | None) -> str | None:
    if not text:
        return None
    compact = " ".join(text.split())
    match = re.search(
        r"(?i)(obnovljen|objavljen)\s*:?\s*(\d{1,2})\.(\d{1,2})\.(\d{4})\s*u\s*(\d{1,2}:\d{2})",
        compact,
    )
    if not match:
        return None
    day, month, year, clock = match.group(2), match.group(3), match.group(4), match.group(5)
    return f"{year}-{month.zfill(2)}-{day.zfill(2)} {clock}"


def extract_ids_from_nuxt_payload(html: str) -> list[str]:
    # Fallback for request responses where listings are only embedded in window.__NUXT__.
    return list(dict.fromkeys(re.findall(r"\bid:(\d{6,}),type:", html)))


def fetch_listing_details(session: requests.Session, listing_url: str) -> dict:
    try:
        sleep_between_requests()
        response = session.get(listing_url, headers=HEADERS, timeout=25)
        response.raise_for_status()
    except requests.RequestException:
        return {
            "title": None,
            "price": None,
            "type": None,
            "posted": None,
            "is_shop": False,
        }

    soup = BeautifulSoup(response.text, "html.parser")
    page_text = soup.get_text("\n", strip=True)
    lines = [line.strip() for line in page_text.splitlines() if line.strip()]

    title_el = soup.find("h1")
    title = title_el.get_text(" ", strip=True) if title_el else None
    price = parse_price(page_text)
    item_type = detect_item_type(lines)
    posted = None
    for index, line in enumerate(lines):
        lowered = line.lower()
        if lowered.startswith("obnovljen") or lowered.startswith("objavljen"):
            if index + 1 < len(lines):
                posted = normalize_posted(f"{line} {lines[index + 1]}")
            else:
                posted = normalize_posted(line)
            break

    is_shop = (
        "OLX SHOP" in soup.get_text(" ", strip=True)
        or 'type="shop"' in response.text
        or 'type:"shop"' in response.text
    )

    return {
        "title": title,
        "price": price,
        "type": item_type,
        "posted": posted,
        "is_shop": is_shop,
    }


def parse_listings(html: str, session: requests.Session, seen_ids: set[str]) -> tuple[list[dict], int]:
    soup = BeautifulSoup(html, "html.parser")
    results: list[dict] = []
    skipped_duplicates = 0
    cards = soup.select('main a[href^="/artikal/"]')

    if not cards:
        nuxt_ids = extract_ids_from_nuxt_payload(html)
        if nuxt_ids:
            print(f"Using Nuxt payload fallback ({len(nuxt_ids)} IDs found)")
        for listing_id in nuxt_ids:
            if listing_id in seen_ids:
                print(f"Skipped duplicate: {listing_id}")
                skipped_duplicates += 1
                continue

            details = fetch_listing_details(session, f"https://olx.ba/artikal/{listing_id}")
            results.append(
                {
                    "id": listing_id,
                    "title": details["title"],
                    "price": details["price"],
                    "type": details["type"],
                    "posted": details["posted"],
                    "is_shop": details["is_shop"],
                }
            )
            seen_ids.add(listing_id)
            print(f"New listing: {listing_id}")
        return results, skipped_duplicates

    for card in cards:
        href = card.get("href", "")
        listing_id = extract_id(href)
        if not listing_id or listing_id in seen_ids:
            if listing_id:
                print(f"Skipped duplicate: {listing_id}")
                skipped_duplicates += 1
            continue

        title_el = card.find(["h1", "h2", "h3"])
        title = title_el.get_text(" ", strip=True) if title_el else re.sub(r"\s+", " ", card.get_text(" ", strip=True))

        text = card.get_text(" ", strip=True)
        price = parse_price(text)
        posted_match = re.search(r"prije\s+[^\n]+$", text, flags=re.I)
        posted = posted_match.group(0) if posted_match else None
        is_shop = "OLX SHOP" in text

        details = fetch_listing_details(session, urljoin("https://olx.ba", href))
        if not title:
            title = details["title"]
        if price is None:
            price = details["price"]
        if details["posted"]:
            posted = details["posted"]
        if details["is_shop"]:
            is_shop = True

        results.append(
            {
                "id": listing_id,
                "title": title,
                "price": price,
                "type": details["type"],
                "posted": posted,
                "is_shop": is_shop,
            }
        )
        seen_ids.add(listing_id)
        print(f"New listing: {listing_id}")
    return results, skipped_duplicates


def push_to_google_sheets(listings: list[dict], spreadsheet_name: str, credentials_file: str) -> int:
    if not listings:
        return 0

    rows = []
    for listing in listings:
        listing_id = str(listing.get("id", "")).strip()
        if not listing_id:
            continue
        rows.append(
            [
                f'=HYPERLINK("https://olx.ba/artikal/{listing_id}","{listing_id}")',
                listing.get("title"),
                listing.get("price"),
                listing.get("type"),
                listing.get("posted"),
                listing.get("is_shop"),
            ]
        )

    if not rows:
        return 0

    import gspread
    from google.oauth2.service_account import Credentials

    scopes = [
        "https://www.googleapis.com/auth/spreadsheets",
        "https://www.googleapis.com/auth/drive",
    ]
    creds = Credentials.from_service_account_file(credentials_file, scopes=scopes)
    client = gspread.authorize(creds)
    sheet = client.open_by_key("SPREADSHEET_ID").sheet1
    sheet.append_rows(rows, value_input_option="USER_ENTERED")
    return len(rows)


def main() -> None:
    parser = argparse.ArgumentParser(description="Scrape OLX.ba RTX 3060 Ti listings.")
    parser.add_argument("--pages", type=int, default=5, help="Number of pages to scan")
    parser.add_argument("--out", default=str(RESULTS_FILE), help="Output JSON file")
    parser.add_argument("--seen", default=str(SEEN_FILE), help="Persistent seen-id JSON file")
    parser.add_argument("--sheet-name", default=os.getenv("GOOGLE_SHEET_NAME"), help="Google Spreadsheet name")
    parser.add_argument("--credentials", default="credentials.json", help="Path to Google service account JSON")
    args = parser.parse_args()

    results_path = Path(args.out)
    seen_path = Path(args.seen)
    session = requests.Session()
    seen_ids = load_existing_ids(seen_path)
    all_results: list[dict] = []
    skipped_duplicates_total = 0

    for page in range(1, args.pages + 1):
        page_url = build_page_url(START_URL, page)
        try:
            html = fetch_page(session, page_url)
        except requests.RequestException as exc:
            print(f"Request failed on page {page}: {exc}")
            break

        page_results, skipped_duplicates = parse_listings(html, session, seen_ids)
        skipped_duplicates_total += skipped_duplicates
        if not page_results:
            print(f"No new listings on page {page}, stopping early.")
            break

        all_results.extend(page_results)
        print(f"Page {page}: {len(page_results)} new listings")
        save_results(all_results, seen_ids, results_path, seen_path)
        sleep_between_requests()

    save_results(all_results, seen_ids, results_path, seen_path)
    print(f"New listings found: {len(all_results)}")
    print(f"Skipped duplicates: {skipped_duplicates_total}")

    if args.sheet_name:
        try:
            sent_rows = push_to_google_sheets(all_results, args.sheet_name, args.credentials)
            print(f"Sent {sent_rows} rows to Google Sheets")
        except Exception as exc:
            print(f"Google Sheets error: {exc}")
    else:
        print("Google Sheets error: spreadsheet name not provided (use --sheet-name or GOOGLE_SHEET_NAME)")

    print(f"Saved {len(all_results)} new listings to {results_path}")


if __name__ == "__main__":
    main()
