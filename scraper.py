import re
from urllib.parse import urljoin, urlparse, urlunparse
import requests
from bs4 import BeautifulSoup
from google.genai import types

from db import compute_hash, extract_fiscal_year_from_text, normalize_url

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,application/pdf,image/avif,image/webp,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
    "Upgrade-Insecure-Requests": "1",
}

DOC_KEYWORDS = (
    "minute", "agenda", "packet", "board", "special called", "public hearing",
    "budget", "session", "work session", "disbursement", "ordinance", "resolution",
    "january", "february", "march", "april", "may", "june",
    "july", "august", "september", "october", "november", "december",
)

SKIP_KEYWORDS = (
    "facebook.com", "youtube.com", "twitter.com", "instagram.com",
    "skyward", "pay property", "mailto:", "tel:", "javascript:", "login",
    "sitemap.php", "accessibility",
)

REVIZE_ROOT_PREFIXES = (
    "cms/", "documentcenter/", "document_center/", "revize/", "docs/", "_assets_/", "departments/", "government/"
)

def make_http_session(referer: str = "") -> requests.Session:
    s = requests.Session()
    hdrs = dict(HEADERS)
    if referer:
        hdrs["Referer"] = referer
    s.headers.update(hdrs)
    return s

def resolve_portal_href(portal_url: str, base_tag_href: str, raw_href: str) -> str:
    raw_href = raw_href.strip()
    if raw_href.startswith(("http://", "https://", "//")):
        return urljoin(portal_url, raw_href)

    if base_tag_href:
        effective_base = urljoin(portal_url, base_tag_href)
        return urljoin(effective_base, raw_href)

    parsed_portal = urlparse(portal_url)
    root_base = f"{parsed_portal.scheme}://{parsed_portal.netloc}/"

    clean_rel = raw_href.lstrip("./")
    if raw_href.startswith("/") or clean_rel.lower().startswith(REVIZE_ROOT_PREFIXES):
        return urljoin(root_base, raw_href if raw_href.startswith("/") else "/" + clean_rel)

    return urljoin(portal_url, raw_href)

def discover_portal_documents(portal_url: str, portal_label: str = "") -> list[dict]:
    parsed_p = urlparse(portal_url)
    site_root = f"{parsed_p.scheme}://{parsed_p.netloc}/"
    session = make_http_session(referer=site_root)
    resp = session.get(portal_url, timeout=20)
    resp.raise_for_status()
    soup = BeautifulSoup(resp.text, "html.parser")

    base_tag = soup.find("base", href=True)
    base_tag_href = base_tag["href"].strip() if base_tag else ""

    discovered = []
    seen_urls = set()

    for a in soup.find_all("a", href=True):
        raw_href = a["href"].strip()
        if not raw_href or raw_href.startswith("#"):
            continue
        low_href = raw_href.lower()
        if any(sk in low_href for sk in SKIP_KEYWORDS):
            continue

        full_url = resolve_portal_href(portal_url, base_tag_href, raw_href)
        norm_url = normalize_url(full_url)
        if norm_url in seen_urls:
            continue

        link_text = " ".join(a.get_text(" ", strip=True).split())
        title_attr = a.get("title", "").strip()
        parent_text = ""
        if a.parent:
            parent_text = " ".join(a.parent.get_text(" ", strip=True).split())[:140]

        display_title = link_text or title_attr or full_url.split("/")[-1]
        combined_text = f"{display_title} {parent_text}".lower()

        is_pdf_ext = ".pdf" in low_href
        is_finalsite_doc = "/fs/resource-manager/view/" in low_href or "resources.finalsite.net" in low_href
        is_revize_doc = (
            ("cms/" in low_href or "/docs/" in low_href or "documentcenter" in low_href or "document_center" in low_href or "revize" in low_href)
            and not low_href.endswith((".php", ".html", ".htm"))
        )
        is_generic_doc = "viewfile" in low_href or "agendacenter/viewfile" in low_href
        has_doc_words = any(k in combined_text or k in low_href for k in DOC_KEYWORDS)

        if is_pdf_ext or is_finalsite_doc or is_revize_doc or is_generic_doc or (
            has_doc_words and low_href.endswith((".doc", ".docx"))
        ):
            if len(display_title) < 8 and parent_text:
                display_title = parent_text[:100]

            date_match = re.search(r"(\d{2}-\d{2}-20\d{2}|20\d{2}-\d{2}-\d{2})", parent_text)
            doc_date_hint = date_match.group(1) if date_match else ""
            fy_hint = extract_fiscal_year_from_text(display_title, full_url, doc_date_hint)

            seen_urls.add(norm_url)
            discovered.append({
                "portal": portal_label or urlparse(portal_url).netloc,
                "title": display_title[:110],
                "url": full_url,
                "norm_url": norm_url,
                "date_hint": doc_date_hint,
                "fy_hint": fy_hint,
            })

    discovered.sort(key=lambda item: item.get("fy_hint") or "", reverse=True)
    return discovered[:45]

def fetch_and_prepare_url(target_url: str):
    parsed = urlparse(target_url)
    site_root = f"{parsed.scheme}://{parsed.netloc}/"
    session = make_http_session(referer=site_root)
    r = session.get(target_url, timeout=25, allow_redirects=True)

    if r.status_code in (403, 404):
        parts = [p for p in parsed.path.split("/") if p]
        for idx, segment in enumerate(parts):
            if segment.lower() in ("cms", "documentcenter", "document_center", "revize", "docs", "_assets_"):
                root_retry_path = "/" + "/".join(parts[idx:])
                retry_url = urlunparse((parsed.scheme, parsed.netloc, root_retry_path, "", parsed.query, ""))
                r_retry = session.get(retry_url, timeout=25, allow_redirects=True)
                if r_retry.status_code == 200:
                    r = r_retry
                    break

    if not r.ok:
        raise requests.HTTPError(
            f"HTTP {r.status_code} ({r.reason}) when fetching {r.url}",
            response=r,
        )

    ctype = r.headers.get("Content-Type", "").lower()
    is_pdf = "application/pdf" in ctype or r.content[:5] == b"%PDF-" or target_url.lower().split("?")[0].endswith(".pdf")

    if is_pdf:
        c_hash = compute_hash(r.content)
        part = types.Part.from_bytes(data=r.content, mime_type="application/pdf")
        return part, c_hash, True, r.url
    else:
        text_content = BeautifulSoup(r.text, "html.parser").get_text(separator="\n")
        c_hash = compute_hash(text_content)
        return text_content, c_hash, False, r.url
