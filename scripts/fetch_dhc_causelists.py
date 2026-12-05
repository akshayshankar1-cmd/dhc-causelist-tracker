import datetime
import json
import os
import re
from urllib.parse import urljoin

import fitz  # PyMuPDF
import requests
from bs4 import BeautifulSoup

BASE_URL = "https://delhihighcourt.nic.in/web/cause-lists/cause-list"
DATA_DIR = "data"
PROCESSED_FILE = os.path.join(DATA_DIR, "processed.json")
INDEX_FILE = os.path.join(DATA_DIR, "index.json")
HEADERS = {
    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
}

CASE_PATTERN = re.compile(
    r"\b("
    r"W\.?\s*P\.?\s*\((?:C|CRL)\)|"
    r"CS\s*\((?:COMM|OS)\)|"
    r"FAO\s*\(OS\)\s*\(COMM\)|FAO\s*\(OS\)|FAO|"
    r"RFA\s*\(OS\)\s*\(COMM\)|RFA\s*\(OS\)|RFA|"
    r"O\.?\s*M\.?\s*P\.?\s*\((?:I|T|EFA|MISC\.?|ENF\.?)?\)\s*\(COMM\)|"
    r"O\.?\s*M\.?\s*P\.?\s*\(COMM\)|O\.?\s*M\.?\s*P\.?|"
    r"ARB\.?\s*P\.?|ARB\.?\s*A\.?\s*\(COMM\)|"
    r"CRL\.?\s*M\.?\s*C\.?|CRL\.?\s*A\.?|CRL\.?\s*REV\.?\s*P\.?|CRL\.?\s*M\.?\s*A\.?|CRL\.?\s*M\.?\s*B\.?|"
    r"BAIL\s+APPLN\.?|"
    r"CM\s*\(M\)|CM\s+APPL\.?|C\.?\s*R\.?\s*P\.?|CONT\.?\s*CAS\s*\(C\)|"
    r"LPA|ITA|CUSAA|CEAC|EX\.?\s*P\.?|EX\.?\s*F\.?\s*A\.?|"
    r"CO\.?\s*PET\.?|CO\.?\s*APP\.?|MAT\.?\s*APP\.?\s*\(F\.?\s*C\.?\)|"
    r"RC\.?\s*REV\.?|RSA|MAC\.?\s*APP\.?|TR\.?\s*P\.?\s*\(C\)|TEST\.?\s*CAS\.?|I\.?\s*A\.?"
    r")\s*[-./ ]?\s*(\d{1,6})\s*/\s*(\d{4})\b",
    re.IGNORECASE,
)

COURT_PATTERN = re.compile(r"COURT\s+NO\.?\s*[:\-]?\s*([A-Z0-9-]+)", re.IGNORECASE)
ITEM_PATTERN = re.compile(r"^\s*(\d{1,4})\.\s+")


def canonical_key(case_type: str, number: str, year: str) -> str:
    clean_type = re.sub(r"[^A-Z0-9]", "", case_type.upper())
    return f"{clean_type}|{int(number)}|{year}"


def parse_date(date_str: str):
    date_str = date_str.strip()
    for fmt in ("%d-%m-%Y", "%d.%m.%Y", "%d/%m/%Y"):
        try:
            return datetime.datetime.strptime(date_str, fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue
    return None


def fetch_html(url: str) -> str:
    try:
        r = requests.get(url, headers=HEADERS, timeout=30)
        r.raise_for_status()
        return r.text
    except requests.exceptions.SSLError:
        r = requests.get(url, headers=HEADERS, timeout=30, verify=False)
        r.raise_for_status()
        return r.text


def fetch_pdf_bytes(url: str) -> bytes:
    try:
        r = requests.get(url, headers=HEADERS, timeout=90)
        r.raise_for_status()
        return r.content
    except requests.exceptions.SSLError:
        r = requests.get(url, headers=HEADERS, timeout=90, verify=False)
        r.raise_for_status()
        return r.content


def scrape_listing_entries(max_pages: int = 2):
    entries = []
    seen_urls = set()
    for page in range(max_pages):
        url = BASE_URL if page == 0 else f"{BASE_URL}?page={page}"
        html = fetch_html(url)
        soup = BeautifulSoup(html, "html.parser")
        for row in soup.select("table tbody tr"):
            cols = row.find_all("td")
            if len(cols) < 4:
                continue
            title = " ".join(cols[1].get_text(" ", strip=True).split())
            iso_date = parse_date(cols[2].get_text(" ", strip=True))
            link = cols[3].find("a", href=True)
            if not iso_date or not link:
                continue
            pdf_url = urljoin(BASE_URL, link["href"])
            if pdf_url in seen_urls:
                continue
            seen_urls.add(pdf_url)
            entries.append({
                "title": title,
                "date": iso_date,
                "url": pdf_url,
                "is_deletion": any(k in title.lower() for k in ("deletion", "corrigendum")),
            })
    return entries


def extract_cases_from_pdf(pdf_bytes: bytes, entry: dict):
    hits = {}
    doc = fitz.open(stream=pdf_bytes, filetype="pdf")
    current_court = ""
    try:
        for page in doc:
            text = page.get_text("text")
            current_item = ""
            for line in text.splitlines():
                cm = COURT_PATTERN.search(line)
                if cm:
                    current_court = cm.group(1)
                im = ITEM_PATTERN.match(line)
                if im:
                    current_item = im.group(1)
                if "DISPOSED ON" in line.upper():
                    continue
                for m in CASE_PATTERN.finditer(line):
                    key = canonical_key(m.group(1), m.group(2), m.group(3))
                    if key not in hits:
                        hits[key] = {
                            "raw": m.group(0).strip(),
                            "list_title": entry["title"],
                            "court": current_court,
                            "item": current_item,
                            "is_deletion": entry["is_deletion"],
                            "pdf_url": entry["url"],
                        }
    finally:
        doc.close()
    return hits


def main():
    os.makedirs(DATA_DIR, exist_ok=True)
    processed = {}
    if os.path.exists(PROCESSED_FILE):
        with open(PROCESSED_FILE, "r", encoding="utf-8") as f:
            processed = json.load(f)

    cutoff = (datetime.date.today() - datetime.timedelta(days=14)).strftime("%Y-%m-%d")
    entries = scrape_listing_entries(max_pages=2)
    updated_dates = set()

    for entry in entries:
        if entry["date"] < cutoff:
            continue
        if entry["url"] in processed:
            continue
        print(f"Downloading: {entry['title']} ({entry['date']})")
        try:
            pdf_bytes = fetch_pdf_bytes(entry["url"])
            hits = extract_cases_from_pdf(pdf_bytes, entry)
        except Exception as exc:
            print(f"Failed {entry['url']}: {exc}")
            continue

        day_path = os.path.join(DATA_DIR, f"{entry['date']}.json")
        if os.path.exists(day_path):
            with open(day_path, "r", encoding="utf-8") as f:
                day_data = json.load(f)
        else:
            day_data = {"date": entry["date"], "lists": [], "cases": {}}

        day_data["lists"].append({
            "title": entry["title"],
            "url": entry["url"],
            "is_deletion": entry["is_deletion"],
            "case_count": len(hits),
        })

        for key, info in hits.items():
            day_data["cases"].setdefault(key, []).append(info)

        with open(day_path, "w", encoding="utf-8") as f:
            json.dump(day_data, f, separators=(",", ":"))

        processed[entry["url"]] = {
            "date": entry["date"],
            "title": entry["title"],
            "case_count": len(hits),
        }
        updated_dates.add(entry["date"])

    with open(PROCESSED_FILE, "w", encoding="utf-8") as f:
        json.dump(processed, f, indent=2, sort_keys=True)

    available_dates = sorted(
        [fn[:-5] for fn in os.listdir(DATA_DIR) if re.match(r"^\d{4}-\d{2}-\d{2}\.json$", fn)],
        reverse=True,
    )
    index_data = {
        "updated_at_utc": datetime.datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ"),
        "dates": available_dates[:30],
    }
    with open(INDEX_FILE, "w", encoding="utf-8") as f:
        json.dump(index_data, f, indent=2)

    print(f"Done. Updated dates: {sorted(updated_dates)}")


if __name__ == "__main__":
    main()
