import os
import re
import time
import base64
import hashlib
import json
import sqlite3
import smtplib
from email.message import EmailMessage
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import urljoin, urlparse, urlunparse, quote

import requests
import pandas as pd
import plotly.express as px
import streamlit as st
from bs4 import BeautifulSoup
from pydantic import BaseModel, Field
from google import genai
from google.genai import types

# ==========================================
# 1. Defaults for Fayetteville, TN & Schemas
# ==========================================
DEFAULT_TOWN = "Fayetteville"
DEFAULT_STATE = "Tennessee"
DEFAULT_COUNCIL_MINUTES_URL = "https://www.fayettevilletn.com/government/board_of_mayor___alderman/minutes_of_the_board.php"
DEFAULT_COUNCIL_AGENDA_URL = "https://www.fayettevilletn.com/government/bma_board_agenda.php"
DEFAULT_SCHOOL_URL = "https://www.fcsboe.org/about-us/school-board"

CIVIC_GLOSSARY = {
    "Grant": "Money awarded to a city or school district (often by a state or federal agency or foundation) for a specific purpose. Grants frequently require matching local funds, strict reporting, or time-limited spending—meaning programs can face funding cliffs when the grant expires.",
    "Zoning Code": "Local laws dividing town land into districts (such as residential, commercial, industrial, or agricultural) that control what can be built, how tall buildings can be, setbacks from property lines, parking rules, and allowed uses.",
    "Rezoning / Zoning Amendment": "Changing the official zoning classification of a specific parcel or area (for example, from residential to commercial or multi-family), which alters allowed land uses and neighboring property dynamics.",
    "Variance": "Official permission to deviate slightly from a specific zoning rule (such as a building setback or lot-size rule) due to unique property hardship, without changing the underlying zoning map.",
    "Ordinance": "A binding local law passed by a municipal governing body (like the Board of Mayor & Aldermen) that carries legal force and penalties, typically requiring multiple readings.",
    "Resolution": "A formal statement of policy, approval, authorization, or opinion by a council or school board—often used for contracts, budgets, appointments, or specific administrative actions rather than creating a standing code rule.",
    "Sole-Source / No-Bid Contract": "Awarding a contract to a single vendor without competitive bidding, allowed only under narrow statutory exceptions (such as a single qualified supplier or genuine emergency). Worth watching closely for cost and fairness.",
    "Contract Splitting": "Breaking what is effectively one larger purchase or project into multiple smaller payments or purchase orders below a competitive-bidding dollar threshold. Flagged in the Money & Radar tab when cumulative payments cross your threshold.",
    "General Fund": "The main operating pot of unrestricted local tax and fee revenue used for everyday public services like police, fire, streets, administration, and local school operations.",
    "Enterprise Fund": "A self-supporting municipal account funded by user fees (such as water, sewer, or utilities) rather than general property taxes, meant to cover its own operating and capital costs.",
    "Capital Outlay / Capital Project": "Spending on long-term physical assets or major improvements—such as buildings, roofs, buses, heavy equipment, or infrastructure—rather than day-to-day supplies or salaries.",
    "Bond / Debt Service": "Borrowed money raised by issuing municipal bonds (often for major facilities or infrastructure), repaid over years with interest ('debt service') from taxes or dedicated revenues.",
    "Budget Amendment": "An official change to an already-adopted annual budget that moves money between departments/line items or adds/reduces expected revenues and appropriations mid-year.",
    "Executive Session": "A closed-door meeting or portion of a meeting permitted by state law for specific subjects—such as pending/threatened litigation, certain real estate negotiations, or personnel matters—where votes on public policy generally must occur in open session.",
    "Consent Agenda": "A group of routine items (such as approving prior minutes or routine reports) voted on together with a single motion unless a board member pulls an item out for separate discussion and vote.",
    "TPRA (Tennessee Public Records Act)": "Tennessee's open-records law (T.C.A. § 10-7-503 et seq.), giving Tennessee citizens the right to inspect and receive copies of non-exempt government records, with a 7-business-day statutory response benchmark.",
}

class VoteRecord(BaseModel):
    official_name: str
    motion_summary: str
    vote: str = Field(description="Yea, Nay, Abstain, or Absent")
    page_number: int = Field(default=1, description="1-based PDF page number where this vote appears (1 if HTML/text)")
    exact_quote: str = Field(default="", description="Short 6-12 word verbatim quote from the text to locate the vote")

class SpendingItem(BaseModel):
    vendor_or_recipient: str
    amount_usd: float
    purpose: str
    funding_source: str = Field(description="General Fund, Grant, Bond, School Federal Projects, Unknown, etc.")
    page_number: int = Field(default=1, description="1-based PDF page number where this dollar item appears (1 if HTML/text)")
    exact_quote: str = Field(default="", description="Short 6-12 word verbatim quote from the text to locate the item")

class WatchdogAlert(BaseModel):
    summary: str = Field(description="Clear description of the red flag or notable item")
    section_or_item: str = Field(description="Agenda item number or heading, e.g. 'Item 7.B' or 'Resolution 26-14'")
    page_number: int = Field(default=1, description="1-based page number where this item appears (1 if HTML/text)")
    exact_quote: str = Field(default="", description="Short 6-12 word verbatim quote from the text to locate the item")

class MeetingAnalysis(BaseModel):
    meeting_date: str = Field(description="YYYY-MM-DD format if available")
    meeting_year: str = Field(default="", description="4-digit meeting year YYYY, e.g. '2026'")
    body_name: str = Field(description="e.g., Board of Mayor and Aldermen, Fayetteville City Schools Board of Education")
    executive_summary: str
    key_alerts: list[WatchdogAlert] = Field(
        description="Red flags: no-bid/sole-source contracts, fee/tax hikes, zoning variances, budget amendments, debt, executive sessions"
    )
    spending_items: list[SpendingItem]
    votes: list[VoteRecord]

# ==========================================
# 2. Year Helpers, SQLite DB & Migrations
# ==========================================
DB_PATH = "civic_watchdog.db"
UPLOAD_DIR = Path("saved_packets")
UPLOAD_DIR.mkdir(exist_ok=True)

def extract_year_from_text(*texts: str) -> str:
    for txt in texts:
        if not txt:
            continue
        match = re.search(r"\b(20\d{2})\b", str(txt))
        if match:
            return match.group(1)
    return datetime.now().strftime("%Y")

def resolve_meeting_year(analysis: MeetingAnalysis, source_title: str = "", source_url: str = "") -> str:
    explicit = (analysis.meeting_year or "").strip()
    if re.fullmatch(r"20\d{2}", explicit):
        return explicit
    return extract_year_from_text(analysis.meeting_date, explicit, source_title, source_url)

def get_db():
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn

def ensure_columns(cur, table_name: str, new_cols: dict[str, str]):
    existing = {row["name"] for row in cur.execute(f"PRAGMA table_info({table_name})").fetchall()}
    for col, col_def in new_cols.items():
        if col not in existing:
            cur.execute(f"ALTER TABLE {table_name} ADD COLUMN {col} {col_def}")

def init_db():
    conn = get_db()
    cur = conn.cursor()
    cur.executescript("""
        CREATE TABLE IF NOT EXISTS settings (
            key TEXT PRIMARY KEY,
            value TEXT
        );
        CREATE TABLE IF NOT EXISTS meetings (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            meeting_date TEXT,
            meeting_year TEXT DEFAULT '',
            body_name TEXT,
            source_title TEXT,
            source_url TEXT DEFAULT '',
            local_pdf_path TEXT DEFAULT '',
            content_hash TEXT DEFAULT '',
            executive_summary TEXT,
            alerts_json TEXT,
            created_at TEXT
        );
        CREATE TABLE IF NOT EXISTS votes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            meeting_id INTEGER,
            meeting_date TEXT,
            meeting_year TEXT DEFAULT '',
            body_name TEXT,
            official_name TEXT,
            motion_summary TEXT,
            vote TEXT,
            page_number INTEGER DEFAULT 1,
            exact_quote TEXT DEFAULT ''
        );
        CREATE TABLE IF NOT EXISTS spending (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            meeting_id INTEGER,
            meeting_date TEXT,
            meeting_year TEXT DEFAULT '',
            body_name TEXT,
            vendor TEXT,
            amount_usd REAL,
            purpose TEXT,
            funding_source TEXT,
            page_number INTEGER DEFAULT 1,
            exact_quote TEXT DEFAULT ''
        );
        CREATE TABLE IF NOT EXISTS outbound_queue (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            action_type TEXT,
            recipient_email TEXT,
            subject TEXT,
            body TEXT,
            status TEXT DEFAULT 'PENDING_APPROVAL',
            sent_at TEXT,
            followup_due_date TEXT,
            created_at TEXT
        );
    """)
    ensure_columns(
        cur,
        "meetings",
        {
            "meeting_year": "TEXT DEFAULT ''",
            "source_url": "TEXT DEFAULT ''",
            "local_pdf_path": "TEXT DEFAULT ''",
            "content_hash": "TEXT DEFAULT ''",
        },
    )
    ensure_columns(
        cur,
        "votes",
        {
            "meeting_year": "TEXT DEFAULT ''",
            "page_number": "INTEGER DEFAULT 1",
            "exact_quote": "TEXT DEFAULT ''",
        },
    )
    ensure_columns(
        cur,
        "spending",
        {
            "meeting_year": "TEXT DEFAULT ''",
            "page_number": "INTEGER DEFAULT 1",
            "exact_quote": "TEXT DEFAULT ''",
        },
    )

    for m_row in cur.execute("SELECT id, meeting_date, meeting_year, source_title, source_url, created_at FROM meetings WHERE COALESCE(meeting_year, '') = ''").fetchall():
        yr = extract_year_from_text(m_row["meeting_date"], m_row["source_title"], m_row["source_url"], m_row["created_at"])
        cur.execute("UPDATE meetings SET meeting_year = ? WHERE id = ?", (yr, m_row["id"]))
        cur.execute("UPDATE votes SET meeting_year = ? WHERE meeting_id = ? AND COALESCE(meeting_year, '') = ''", (yr, m_row["id"]))
        cur.execute("UPDATE spending SET meeting_year = ? WHERE meeting_id = ? AND COALESCE(meeting_year, '') = ''", (yr, m_row["id"]))

    conn.commit()
    return conn

def get_setting(conn, key: str, default: str = "") -> str:
    row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    val = row["value"] if row else ""
    return val if val else default

def set_setting(conn, key: str, value: str):
    conn.execute(
        "INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, value),
    )
    conn.commit()

def resolve_access_pin() -> str:
    try:
        secret_pin = str(st.secrets.get("APP_ACCESS_PIN", "")).strip()
        if secret_pin:
            return secret_pin
    except Exception:
        pass
    return (os.environ.get("APP_ACCESS_PIN") or "").strip()

def get_server_gemini_key() -> str:
    env_key = (os.environ.get("GEMINI_API_KEY") or "").strip()
    if env_key:
        return env_key
    try:
        return str(st.secrets.get("GEMINI_API_KEY", "")).strip()
    except Exception:
        return ""

def resolve_active_api_key(conn) -> tuple[str, str]:
    """Returns (active_key, mode) where mode is 'user', 'server', 'locked', or 'none'."""
    user_key = (get_setting(conn, "api_key", "") or "").strip()
    if user_key:
        return user_key, "user"

    server_key = get_server_gemini_key()
    if not server_key:
        return "", "none"

    required_pin = resolve_access_pin()
    entered_pin = (st.session_state.get("entered_access_pin") or "").strip()
    if not required_pin or entered_pin == required_pin:
        return server_key, "server"

    return "", "locked"

# ==========================================
# 3. Body & Year Filter Helpers
# ==========================================
def body_sql_filter(body_key: str, alias: str = "m") -> tuple[str, list]:
    col_body = f"LOWER(COALESCE({alias}.body_name, ''))"
    col_title = f"LOWER(COALESCE({alias}.source_title, ''))"
    col_url = f"LOWER(COALESCE({alias}.source_url, ''))"
    if body_key == "bma":
        clause = (
            f"({col_body} LIKE '%mayor%' OR {col_body} LIKE '%alderman%' OR {col_body} LIKE '%aldermen%' "
            f"OR {col_body} LIKE '%bma%' OR {col_body} LIKE '%council%' OR {col_url} LIKE '%fayettevilletn.com%' "
            f"OR {col_title} LIKE '%bma%')"
        )
        return clause, []
    if body_key == "school":
        clause = (
            f"({col_body} LIKE '%school%' OR {col_body} LIKE '%education%' OR {col_body} LIKE '%fcs%' "
            f"OR {col_url} LIKE '%fcsboe.org%' OR {col_title} LIKE '%school%' OR {col_title} LIKE '%fcs%')"
        )
        return clause, []
    return "1=1", []

def year_sql_filter(selected_year: str, alias: str = "m") -> tuple[str, list]:
    yr = (selected_year or "").strip()
    if not yr or yr == "All Years":
        return "1=1", []
    col_yr = f"COALESCE({alias}.meeting_year, '')"
    col_dt = f"COALESCE({alias}.meeting_date, '')"
    col_cr = f"COALESCE({alias}.created_at, '')"
    clause = f"({col_yr} = ? OR SUBSTR({col_dt}, 1, 4) = ? OR {col_dt} LIKE ? OR SUBSTR({col_cr}, 1, 4) = ?)"
    return clause, [yr, yr, f"%{yr}%", yr]

# ==========================================
# 4. Duplicate Detection & Cleanup Helpers
# ==========================================
def normalize_url(u: str) -> str:
    if not u:
        return ""
    parsed = urlparse(u.strip())
    clean_query = "&".join(
        p for p in parsed.query.split("&") if p and not p.lower().startswith("t=")
    )
    return urlunparse((parsed.scheme, parsed.netloc.lower(), parsed.path.rstrip("/"), "", clean_query, ""))

def normalize_label(s: str) -> str:
    return " ".join((s or "").lower().split())

def compute_hash(data: bytes | str) -> str:
    if isinstance(data, str):
        data = data.encode("utf-8", errors="ignore")
    return hashlib.sha256(data).hexdigest()

def find_existing_meeting(conn, content_hash: str = "", source_url: str = ""):
    norm_u = normalize_url(source_url)
    if content_hash:
        row = conn.execute(
            "SELECT id, meeting_date, body_name, source_title FROM meetings WHERE content_hash = ? LIMIT 1",
            (content_hash,),
        ).fetchone()
        if row:
            return row
    if norm_u:
        for r in conn.execute("SELECT id, meeting_date, body_name, source_title, source_url FROM meetings WHERE source_url != ''").fetchall():
            if normalize_url(r["source_url"]) == norm_u:
                return r
    return None

def delete_meeting(conn, meeting_id: int) -> tuple[int, int]:
    cur = conn.cursor()
    row = cur.execute("SELECT local_pdf_path FROM meetings WHERE id = ?", (meeting_id,)).fetchone()
    if row and row["local_pdf_path"]:
        pdf_file = Path(row["local_pdf_path"])
        if pdf_file.exists():
            try:
                pdf_file.unlink()
            except OSError:
                pass
    del_votes = cur.execute("DELETE FROM votes WHERE meeting_id = ?", (meeting_id,)).rowcount
    del_spend = cur.execute("DELETE FROM spending WHERE meeting_id = ?", (meeting_id,)).rowcount
    cur.execute("DELETE FROM meetings WHERE id = ?", (meeting_id,))
    conn.commit()
    return del_votes, del_spend

# ==========================================
# 5. Custom Fayetteville TN & FCS Scrapers
# ==========================================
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
            year_match = re.search(r"\b(20\d{2})\b", f"{display_title} {full_url} {doc_date_hint}")
            year_hint = year_match.group(1) if year_match else ""

            seen_urls.add(norm_url)
            discovered.append({
                "portal": portal_label or urlparse(portal_url).netloc,
                "title": display_title[:110],
                "url": full_url,
                "norm_url": norm_url,
                "date_hint": doc_date_hint,
                "year_hint": year_hint,
            })

    def sort_priority(item):
        yr = item.get("year_hint") or ""
        t = f"{item['title']} {item['url']} {item['date_hint']} {yr}"
        if "2026" in t:
            return 0
        if "2025" in t:
            return 1
        return 2

    discovered.sort(key=sort_priority)
    return discovered[:45]

def fetch_and_prepare_url(target_url: str):
    parsed = urlparse(target_url)
    site_root = f"{parsed.scheme}://{parsed.netloc}/"
    session = make_http_session(referer=site_root)
    r = session.get(target_url, timeout=25, allow_redirects=True)

    if r.status_code == 404:
        parts = [p for p in parsed.path.split("/") if p]
        for idx, segment in enumerate(parts):
            if segment.lower() in ("cms", "documentcenter", "document_center", "revize", "docs", "_assets_"):
                root_retry_path = "/" + "/".join(parts[idx:])
                retry_url = urlunparse((parsed.scheme, parsed.netloc, root_retry_path, "", parsed.query, ""))
                r_retry = session.get(retry_url, timeout=25, allow_redirects=True)
                if r_retry.status_code == 200:
                    r = r_retry
                    break

    r.raise_for_status()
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

# ==========================================
# 6. Gemini Client & Watchdog AI Functions
# ==========================================
MODEL_ID = "gemini-3.5-flash-lite"

def run_gemini_text(api_key: str, contents, config: types.GenerateContentConfig | None = None):
    clean_key = (api_key or "").strip()
    if not clean_key:
        raise ValueError("Enter a valid access PIN or your own Gemini API key in the sidebar first.")
    with genai.Client(api_key=clean_key) as client:
        return client.models.generate_content(
            model=MODEL_ID,
            contents=contents,
            config=config,
        )

def analyze_content(api_key: str, town: str, state: str, content_part, body_hint: str = "") -> MeetingAnalysis:
    hint_line = f"Document came from portal: {body_hint}. Use the exact official governing body name (e.g., 'Board of Mayor and Aldermen' or 'Fayetteville City Schools Board of Education').\n" if body_hint else ""
    prompt = f"""
    You are a non-partisan municipal watchdog analyst for {town}, {state}.
    {hint_line}Analyze this agenda or minutes document.
    1. Summarize what matters to local residents, parents, and taxpayers in plain English. When you use a municipal/budget/zoning term (such as grant, zoning, variance, ordinance, resolution, sole-source, enterprise fund, bond, or executive session), briefly clarify what it means in plain language.
    2. Include meeting_date (YYYY-MM-DD if available) and meeting_year (4-digit year YYYY, e.g. '2026').
    3. Flag any no-bid/sole-source contracts, budget amendments, tax/rate increases, rezoning, debt issuance, grant conditions, or executive sessions.
    4. Extract every dollar appropriation, disbursement total, grant, contract, or expenditure item.
    5. Extract every roll-call or recorded vote by official name (including motion maker/seconder votes when recorded). If this is an upcoming agenda with no votes yet, return an empty list for votes.
    IMPORTANT: For EVERY alert, spending_item, and vote, record the exact 1-based PDF page_number where it appears and a short 6-12 word verbatim exact_quote from that spot.
    """
    response = run_gemini_text(
        api_key=api_key,
        contents=[prompt, content_part],
        config=types.GenerateContentConfig(
            response_mime_type="application/json",
            response_schema=MeetingAnalysis,
            temperature=0.1,
        ),
    )
    return MeetingAnalysis.model_validate_json(response.text)

def save_analysis(
    conn,
    source_title: str,
    analysis: MeetingAnalysis,
    source_url: str = "",
    local_pdf_path: str = "",
    content_hash: str = "",
):
    meeting_yr = resolve_meeting_year(analysis, source_title=source_title, source_url=source_url)
    cur = conn.cursor()
    alerts_payload = [a.model_dump() for a in analysis.key_alerts]
    cur.execute(
        """INSERT INTO meetings
           (meeting_date, meeting_year, body_name, source_title, source_url, local_pdf_path, content_hash, executive_summary, alerts_json, created_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            analysis.meeting_date,
            meeting_yr,
            analysis.body_name,
            source_title,
            source_url,
            local_pdf_path,
            content_hash,
            analysis.executive_summary,
            json.dumps(alerts_payload),
            datetime.now().isoformat(),
        ),
    )
    meeting_id = cur.lastrowid

    for v in analysis.votes:
        cur.execute(
            """INSERT INTO votes (meeting_id, meeting_date, meeting_year, body_name, official_name, motion_summary, vote, page_number, exact_quote)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                meeting_id,
                analysis.meeting_date,
                meeting_yr,
                analysis.body_name,
                v.official_name,
                v.motion_summary,
                v.vote,
                v.page_number,
                v.exact_quote,
            ),
        )
    for s in analysis.spending_items:
        cur.execute(
            """INSERT INTO spending (meeting_id, meeting_date, meeting_year, body_name, vendor, amount_usd, purpose, funding_source, page_number, exact_quote)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                meeting_id,
                analysis.meeting_date,
                meeting_yr,
                analysis.body_name,
                s.vendor_or_recipient,
                s.amount_usd,
                s.purpose,
                s.funding_source,
                s.page_number,
                s.exact_quote,
            ),
        )
    conn.commit()

def build_deep_link(source_url: str, page_number: int, exact_quote: str) -> str:
    if not source_url:
        return ""
    base = source_url.split("#")[0]
    page_num = max(1, int(page_number or 1))
    low = base.lower()
    if ".pdf" in low or "viewfile" in low or "/fs/resource-manager/view/" in low or "finalsite.net" in low or "cms/" in low:
        return f"{base}#page={page_num}"
    if exact_quote:
        snippet = " ".join(exact_quote.strip().split()[:8])
        return f"{base}#:~:text={quote(snippet)}"
    return base

def render_local_pdf_at_page(pdf_path: str, page_number: int):
    data = Path(pdf_path).read_bytes()
    b64 = base64.b64encode(data).decode("utf-8")
    iframe = f'<iframe src="data:application/pdf;base64,{b64}#page={max(1, int(page_number or 1))}" width="100%" height="620px" style="border: 1px solid #ccc; border-radius: 6px;"></iframe>'
    st.markdown(iframe, unsafe_allow_html=True)

def send_smtp_email(conn, to_email: str, subject: str, body: str):
    smtp_host = get_setting(conn, "smtp_host", "smtp.gmail.com")
    smtp_port = int(get_setting(conn, "smtp_port", "587"))
    smtp_user = get_setting(conn, "smtp_user", "")
    smtp_pass = get_setting(conn, "smtp_pass", "")

    if not smtp_user or not smtp_pass:
        raise ValueError("SMTP credentials are not configured in the sidebar settings.")

    msg = EmailMessage()
    msg["From"] = smtp_user
    msg["To"] = to_email
    msg["Subject"] = subject
    msg.set_content(body)

    with smtplib.SMTP(smtp_host, smtp_port) as server:
        server.starttls()
        server.login(smtp_user, smtp_pass)
        server.send_message(msg)

# ==========================================
# 7. Reusable Body Workspace, Chart & Glossary UI
# ==========================================
def render_spending_pie_chart(df_spending: pd.DataFrame, section_label: str, yr_suffix: str, key_prefix: str):
    if df_spending.empty or df_spending["Amount"].sum() <= 0:
        st.info(f"No spending items with dollar amounts to chart for {section_label}{yr_suffix}.")
        return

    st.subheader(f"🥧 {section_label}{yr_suffix} — Spending Breakdown Chart")
    c_dim, c_top, c_donut = st.columns([1.8, 1.4, 1.2])
    group_choice = c_dim.selectbox(
        "Group slices by",
        ["Vendor", "Fund", "Date"],
        key=f"pie_grp_{key_prefix}",
    )
    top_n = c_top.slider(
        "Top slices (rest -> Other)",
        min_value=3,
        max_value=12,
        value=7,
        key=f"pie_top_{key_prefix}",
    )
    as_donut = c_donut.checkbox(
        "Donut hole",
        value=True,
        key=f"pie_donut_{key_prefix}",
    )

    grouped = (
        df_spending.groupby(group_choice, dropna=False)["Amount"]
        .sum()
        .reset_index()
    )
    grouped[group_choice] = grouped[group_choice].fillna("Unspecified").astype(str)
    grouped = grouped[grouped["Amount"] > 0].sort_values("Amount", ascending=False)

    if len(grouped) > top_n:
        head_df = grouped.iloc[:top_n].copy()
        other_sum = float(grouped.iloc[top_n:]["Amount"].sum())
        head_df = pd.concat(
            [head_df, pd.DataFrame([{group_choice: "Other", "Amount": other_sum}])],
            ignore_index=True,
        )
        chart_df = head_df
    else:
        chart_df = grouped

    fig = px.pie(
        chart_df,
        names=group_choice,
        values="Amount",
        hole=0.42 if as_donut else 0.0,
        title=f"{section_label}{yr_suffix} Spending by {group_choice}",
    )
    fig.update_traces(
        textposition="inside",
        textinfo="percent+label",
        hovertemplate="<b>%{label}</b><br>Amount: $%{value:,.2f}<br>Share: %{percent}<extra></extra>",
    )
    fig.update_layout(margin=dict(t=45, b=20, l=10, r=10), height=370)
    st.plotly_chart(fig, use_container_width=True)

def render_inline_jargon_helper(api_key: str, town: str, state: str, key_prefix: str):
    with st.expander("💡 Quick Term Explainer (Grants, Zoning Codes, Contracts & More)", expanded=False):
        preset = st.selectbox(
            "Common civic & budget terms",
            ["-- Select a term --"] + list(CIVIC_GLOSSARY.keys()),
            key=f"{key_prefix}_preset",
        )
        if preset != "-- Select a term --":
            st.info(f"**{preset}:** {CIVIC_GLOSSARY[preset]}")

        custom_q = st.text_input(
            "Or ask about a phrase from a packet",
            placeholder="e.g., What does 'R-2 zoning' or 'Title I carryover' mean?",
            key=f"{key_prefix}_custom_q",
        )
        ans_key = f"{key_prefix}_custom_ans"
        if st.button("Explain Term", key=f"{key_prefix}_btn"):
            if not custom_q.strip():
                st.warning("Type a term or phrase above.")
            elif not api_key:
                st.info("Enter the access PIN or your own Gemini API key in the sidebar for custom explanations, or pick a term above.")
            else:
                with st.spinner("Looking up civic definition..."):
                    exp = run_gemini_text(
                        api_key=api_key,
                        contents=(
                            f"Explain the municipal/school-board term or phrase '{custom_q}' in clear, plain English "
                            f"for a resident in {town}, {state}. Keep it practical, accurate, and easy to scan."
                        ),
                    )
                    st.session_state[ans_key] = exp.text

        if st.session_state.get(ans_key):
            st.markdown(st.session_state[ans_key])

def render_body_workspace(
    conn,
    api_key: str,
    town: str,
    state: str,
    body_key: str,
    section_label: str,
    bid_threshold: int,
    force_upload: bool,
    archive_expanded_default: bool = True,
):
    b_clause, b_params = body_sql_filter(body_key, alias="m")

    all_body_meetings = conn.execute(
        f"SELECT m.* FROM meetings m WHERE {b_clause} ORDER BY m.id DESC",
        b_params,
    ).fetchall()

    available_years = sorted(
        {
            (m["meeting_year"] or "").strip() or extract_year_from_text(m["meeting_date"], m["source_title"], m["created_at"])
            for m in all_body_meetings
        },
        reverse=True,
    )
    year_options = ["All Years"] + [y for y in available_years if y]

    yr_col, _ = st.columns([1.4, 3.6])
    selected_year = yr_col.selectbox(
        "Filter by Year",
        options=year_options,
        index=0,
        key=f"yr_filter_{body_key}",
    )

    y_clause, y_params = year_sql_filter(selected_year, alias="m")
    combined_clause = f"({b_clause}) AND ({y_clause})"
    combined_params = list(b_params) + list(y_params)

    ordered_meetings = conn.execute(
        f"SELECT m.* FROM meetings m WHERE {combined_clause} ORDER BY m.id DESC",
        combined_params,
    ).fetchall()

    total_alerts_cnt = sum(len(json.loads(m["alerts_json"] or "[]")) for m in ordered_meetings)

    df_all_spend = pd.read_sql_query(
        f"""
        SELECT s.vendor, s.amount_usd, s.meeting_date, s.body_name, s.purpose
        FROM spending s
        LEFT JOIN meetings m ON s.meeting_id = m.id
        WHERE s.amount_usd > 0 AND ({combined_clause})
        """,
        conn,
        params=combined_params,
    )

    total_spend_amt = float(df_all_spend["amount_usd"].sum()) if not df_all_spend.empty else 0.0
    split_flags_cnt = 0
    rollup_rows = []
    if not df_all_spend.empty:
        df_all_spend["norm_vendor"] = df_all_spend["vendor"].str.strip().str.upper()
        for _, grp in df_all_spend.groupby("norm_vendor"):
            payments = len(grp)
            total_amt = float(grp["amount_usd"].sum())
            max_single = float(grp["amount_usd"].max())
            display_v = grp["vendor"].iloc[0]
            dates_str = ", ".join(sorted(set(grp["meeting_date"].astype(str))))
            is_split_flag = payments >= 2 and max_single < bid_threshold and total_amt >= bid_threshold
            if is_split_flag:
                split_flags_cnt += 1
            status_flag = "🔴 Potential Split" if is_split_flag else ("🟠 Repeat Vendor" if payments >= 2 else "⚪ Single Item")
            rollup_rows.append({
                "Flag": status_flag,
                "Vendor / Recipient": display_v,
                "Payments": payments,
                "Cumulative Total": total_amt,
                "Largest Single Item": max_single,
                "Meetings": dates_str,
            })

    # --- At-a-Glance Summary Strip ---
    yr_suffix = f" ({selected_year})" if selected_year != "All Years" else ""
    m1, m2, m3, m4 = st.columns(4)
    m1.metric(f"Briefings{yr_suffix}", len(ordered_meetings))
    m2.metric(f"Alerts{yr_suffix}", total_alerts_cnt)
    m3.metric(f"Spending{yr_suffix}", f"${total_spend_amt:,.0f}")
    m4.metric(f"Potential Splits{yr_suffix}", split_flags_cnt)

    render_inline_jargon_helper(api_key, town, state, key_prefix=f"inline_{body_key}")

    # --- Meeting Briefings Section ---
    with st.expander(f"📌 {section_label} — Meeting Briefings ({len(ordered_meetings)})", expanded=archive_expanded_default):
        c_search, c_sort, c_exp, c_alerts = st.columns([2.6, 1.2, 1.0, 1.0])
        briefing_search = c_search.text_input(
            "Search briefings",
            placeholder="Search topic, zoning, grant, vendor, or date...",
            label_visibility="collapsed",
            key=f"bsearch_{body_key}",
        )
        sort_choice = c_sort.selectbox(
            "Sort by",
            ["Most Recently Analyzed", "Meeting Date (Newest)"],
            label_visibility="collapsed",
            key=f"sort_{body_key}",
        )
        expand_mode = c_exp.selectbox(
            "Cards",
            ["Top Only", "Expand All", "Collapse All"],
            label_visibility="collapsed",
            key=f"exp_{body_key}",
        )
        only_with_alerts = c_alerts.checkbox("⚠️ Alerts only", value=False, key=f"alertonly_{body_key}")

        if sort_choice == "Meeting Date (Newest)":
            sorted_meetings = sorted(
                ordered_meetings,
                key=lambda r: (r["meeting_date"] or "", r["id"] or 0),
                reverse=True,
            )
        else:
            sorted_meetings = ordered_meetings

        search_q = briefing_search.strip().lower()
        filtered_meetings = []
        for m in sorted_meetings:
            alerts_raw = json.loads(m["alerts_json"] or "[]")
            if only_with_alerts and len(alerts_raw) == 0:
                continue
            if search_q:
                haystack = " ".join([
                    m["meeting_date"] or "",
                    m["meeting_year"] or "",
                    m["body_name"] or "",
                    m["source_title"] or "",
                    m["executive_summary"] or "",
                    m["alerts_json"] or "",
                ]).lower()
                if search_q not in haystack:
                    continue
            filtered_meetings.append(m)

        st.caption(f"Showing {len(filtered_meetings)} of {len(sorted_meetings)} briefings{yr_suffix}")

        if not filtered_meetings:
            st.info(f"No {section_label} briefings match{yr_suffix} yet. Scan or upload a packet in **🗂️ Scan & Ingest All**.")

        for idx_m, m in enumerate(filtered_meetings):
            vote_cnt = conn.execute("SELECT COUNT(*) AS c FROM votes WHERE meeting_id = ?", (m["id"],)).fetchone()["c"]
            spend_cnt = conn.execute("SELECT COUNT(*) AS c FROM spending WHERE meeting_id = ?", (m["id"],)).fetchone()["c"]
            alerts = json.loads(m["alerts_json"] or "[]")
            alert_badge = f" • ⚠️ {len(alerts)} alert(s)" if alerts else ""

            if expand_mode == "Expand All":
                is_exp = True
            elif expand_mode == "Collapse All":
                is_exp = False
            else:
                is_exp = (idx_m == 0)

            with st.expander(
                f"📌 {m['meeting_date']} — {m['body_name']} ({m['source_title']}) • {spend_cnt} spending / {vote_cnt} votes{alert_badge}",
                expanded=is_exp,
            ):
                top_meta, top_del = st.columns([5.2, 1.1])
                with top_meta:
                    src_part = f"[{m['source_title']}]({m['source_url']})" if m["source_url"] else m["source_title"]
                    st.caption(f"Source: {src_part} • Analyzed {m['created_at'][:16].replace('T', ' ')}")
                with top_del:
                    if st.button("🗑️ Delete", key=f"ask_del_{body_key}_{m['id']}", use_container_width=True):
                        st.session_state[f"confirm_del_{m['id']}"] = True

                if st.session_state.get(f"confirm_del_{m['id']}"):
                    st.error(
                        f"Permanently delete **{m['body_name']} ({m['meeting_date']})** along with **{spend_cnt} spending row(s)** and **{vote_cnt} vote record(s)**?"
                    )
                    dc1, dc2, _ = st.columns([1.4, 1, 3.2])
                    if dc1.button("✅ Yes, Delete", key=f"yes_del_{body_key}_{m['id']}", type="primary"):
                        delete_meeting(conn, m["id"])
                        st.session_state.pop(f"confirm_del_{m['id']}", None)
                        st.session_state.pop(f"preview_{m['id']}", None)
                        st.rerun()
                    if dc2.button("Cancel", key=f"no_del_{body_key}_{m['id']}"):
                        st.session_state.pop(f"confirm_del_{m['id']}", None)
                        st.rerun()

                st.write(m["executive_summary"])

                if alerts:
                    st.markdown("**⚠️ Watchdog Alerts**")
                    for a_idx, a in enumerate(alerts):
                        if isinstance(a, str):
                            summary, section, page_num, quote_txt = a, "Item", 1, ""
                        else:
                            summary = a.get("summary", "")
                            section = a.get("section_or_item", "Source")
                            page_num = int(a.get("page_number", 1) or 1)
                            quote_txt = a.get("exact_quote", "")

                        deep_url = build_deep_link(m["source_url"], page_num, quote_txt)
                        quote_line = f"\n\n> *\"{quote_txt}\"*" if quote_txt else ""

                        if deep_url:
                            link_label = f"Jump to {section} (p. {page_num}) ↗"
                            st.warning(f"**[{section} • p. {page_num}]** {summary} — **[{link_label}]({deep_url})**{quote_line}")
                        else:
                            st.warning(f"**[{section} • p. {page_num}]** {summary}{quote_line}")

                        qa1, qa2, qa3, _ = st.columns([1.4, 1.5, 1.2, 2.5])
                        if qa1.button("🎙️ Draft Comment", key=f"ac_com_{body_key}_{m['id']}_{a_idx}"):
                            st.session_state["prefill_comment_topic"] = f"{m['body_name']} ({m['meeting_date']}) — {section}: {summary[:90]}"
                            st.session_state["prefill_comment_stance"] = (
                                f"Regarding {section} (page {page_num} of {m['source_title']}): \"{quote_txt}\". "
                                f"Requesting full transparency, competitive bidding/justification, and taxpayer accountability before final approval."
                            )
                            st.session_state["flash_notice"] = "✅ Pre-filled Public Comment! Open **🎙️ Draft Comment** to review and generate remarks."
                            st.rerun()

                        if qa2.button("📬 Open Records", key=f"ac_foia_{body_key}_{m['id']}_{a_idx}"):
                            st.session_state["prefill_foia_records"] = (
                                f"All contracts, invoices, bid tabulations, vendor proposals, budget worksheets, and staff email correspondence "
                                f"related to {section} ({summary}) referenced on page {page_num} of the {m['meeting_date']} {m['body_name']} document "
                                f"(\"{quote_txt}\")."
                            )
                            st.session_state["flash_notice"] = "✅ Pre-filled Open Records Request! Open **📬 Open Records Queue** to stage it."
                            st.rerun()

                        if m["local_pdf_path"] and Path(m["local_pdf_path"]).exists():
                            if qa3.button(f"📖 Page {page_num}", key=f"pdf_{body_key}_{m['id']}_{a_idx}"):
                                st.session_state[f"preview_{m['id']}"] = page_num

                    preview_page = st.session_state.get(f"preview_{m['id']}")
                    if preview_page and m["local_pdf_path"] and Path(m["local_pdf_path"]).exists():
                        st.markdown(f"**📄 Viewing `{m['source_title']}` — Page {preview_page}:**")
                        if st.button("✖ Close Preview", key=f"close_pdf_{body_key}_{m['id']}"):
                            del st.session_state[f"preview_{m['id']}"]
                            st.rerun()
                        render_local_pdf_at_page(m["local_pdf_path"], preview_page)

    # --- Repeat-Vendor & Contract-Splitting Radar ---
    st.divider()
    rad_h1, rad_h2 = st.columns([3.2, 1.4])
    rad_h1.subheader(f"🚨 {section_label}{yr_suffix} — Repeat-Vendor & Contract-Splitting Radar")
    flagged_only = rad_h2.checkbox("Only flagged / repeat vendors", value=False, key=f"flagonly_{body_key}")

    if rollup_rows:
        df_rollup = pd.DataFrame(rollup_rows).sort_values(by=["Payments", "Cumulative Total"], ascending=[False, False])
        if flagged_only:
            df_rollup = df_rollup[df_rollup["Payments"] >= 2]
        st.dataframe(
            df_rollup,
            use_container_width=True,
            hide_index=True,
            column_config={
                "Cumulative Total": st.column_config.NumberColumn("Cumulative Total", format="$%.2f"),
                "Largest Single Item": st.column_config.NumberColumn("Largest Single Item", format="$%.2f"),
            },
        )
    else:
        st.info(f"No {section_label} spending items recorded{yr_suffix} yet.")

    # --- Spending & Voting Tables + Interactive Spending Pie Chart ---
    st.divider()
    col_m, col_v = st.columns(2)

    with col_m:
        st.subheader(f"💵 {section_label}{yr_suffix} Spending")
        vendor_search = st.text_input("Filter spending by vendor, purpose, or fund", key=f"vsearch_{body_key}")
        query_m = f"""
            SELECT
                s.meeting_date AS Date,
                s.body_name AS Body,
                s.vendor AS Vendor,
                s.amount_usd AS Amount,
                s.purpose AS Purpose,
                s.funding_source AS Fund,
                COALESCE(s.page_number, 1) AS Page,
                COALESCE(s.exact_quote, '') AS Quote,
                COALESCE(m.source_url, '') AS source_url,
                COALESCE(m.local_pdf_path, '') AS local_pdf_path,
                COALESCE(m.source_title, '') AS source_title
            FROM spending s
            LEFT JOIN meetings m ON s.meeting_id = m.id
            WHERE ({combined_clause})
        """
        params_m = list(combined_params)
        if vendor_search:
            query_m += " AND (s.vendor LIKE ? OR s.purpose LIKE ? OR s.funding_source LIKE ?)"
            like = f"%{vendor_search}%"
            params_m.extend([like, like, like])
        query_m += " ORDER BY s.amount_usd DESC"

        df_spending = pd.read_sql_query(query_m, conn, params=params_m)
        if not df_spending.empty:
            df_spending["Source"] = df_spending.apply(
                lambda r: build_deep_link(r["source_url"], r["Page"], r["Quote"]) or None,
                axis=1,
            )
            st.metric("Filtered Spending Total", f"${df_spending['Amount'].sum():,.2f}")
            display_spending = df_spending[["Date", "Body", "Vendor", "Amount", "Purpose", "Fund", "Page", "Source"]]
            st.dataframe(
                display_spending,
                use_container_width=True,
                hide_index=True,
                column_config={
                    "Amount": st.column_config.NumberColumn("Amount", format="$%.2f"),
                    "Page": st.column_config.NumberColumn("Page", format="p. %d"),
                    "Source": st.column_config.LinkColumn("Source Link", display_text="Open Source ↗"),
                },
            )
        else:
            st.info(f"No {section_label} spending items recorded{yr_suffix} yet.")

    with col_v:
        st.subheader(f"🗳️ {section_label}{yr_suffix} Votes")
        vote_search = st.text_input("Filter votes by official name or motion", key=f"votesearch_{body_key}")
        query_v = f"""
            SELECT
                v.meeting_date AS Date,
                v.body_name AS Body,
                v.official_name AS Official,
                v.vote AS Vote,
                v.motion_summary AS Motion,
                COALESCE(v.page_number, 1) AS Page,
                COALESCE(v.exact_quote, '') AS Quote,
                COALESCE(m.source_url, '') AS source_url,
                COALESCE(m.local_pdf_path, '') AS local_pdf_path,
                COALESCE(m.source_title, '') AS source_title
            FROM votes v
            LEFT JOIN meetings m ON v.meeting_id = m.id
            WHERE ({combined_clause})
        """
        params_v = list(combined_params)
        if vote_search:
            query_v += " AND (v.official_name LIKE ? OR v.motion_summary LIKE ?)"
            like = f"%{vote_search}%"
            params_v.extend([like, like])
        query_v += " ORDER BY v.meeting_date DESC"

        df_votes = pd.read_sql_query(query_v, conn, params=params_v)
        if not df_votes.empty:
            df_votes["Source"] = df_votes.apply(
                lambda r: build_deep_link(r["source_url"], r["Page"], r["Quote"]) or None,
                axis=1,
            )
            st.metric("Filtered Vote Records", len(df_votes))
            display_votes = df_votes[["Date", "Body", "Official", "Vote", "Motion", "Page", "Source"]]
            st.dataframe(
                display_votes,
                use_container_width=True,
                hide_index=True,
                column_config={
                    "Page": st.column_config.NumberColumn("Page", format="p. %d"),
                    "Source": st.column_config.LinkColumn("Source Link", display_text="Open Source ↗"),
                },
            )
        else:
            st.info(f"No {section_label} roll-call votes recorded{yr_suffix} yet.")

    if not df_spending.empty:
        st.divider()
        render_spending_pie_chart(df_spending, section_label, yr_suffix, key_prefix=f"{body_key}_{selected_year}")

# ==========================================
# 8. Streamlit Web UI
# ==========================================
st.set_page_config(page_title="Fayetteville Civic Watchdog", layout="wide")
conn = init_db()

if get_setting(conn, "town", "") in ("", "Springfield"):
    set_setting(conn, "town", DEFAULT_TOWN)
if get_setting(conn, "state", "") == "":
    set_setting(conn, "state", DEFAULT_STATE)
if not get_setting(conn, "council_url", ""):
    set_setting(conn, "council_url", DEFAULT_COUNCIL_MINUTES_URL)
if not get_setting(conn, "council_agenda_url", ""):
    set_setting(conn, "council_agenda_url", DEFAULT_COUNCIL_AGENDA_URL)
if not get_setting(conn, "school_url", ""):
    set_setting(conn, "school_url", DEFAULT_SCHOOL_URL)

if "show_first_visit_tutorial" not in st.session_state:
    st.session_state["show_first_visit_tutorial"] = True

# --- Sidebar: Grouped Controls & Backups ---
with st.sidebar:
    st.title("⚙️ Watchdog Controls")

    with st.expander("1. AI Key, PIN & Resident Info", expanded=True):
        st.text_input(
            "Access PIN (if using shared key)",
            value=st.session_state.get("entered_access_pin", ""),
            type="password",
            key="entered_access_pin",
            help="Optional passcode to unlock the app host's shared Gemini key.",
        )
        api_key_input = st.text_input(
            "Your Own Gemini API Key (optional)",
            value=get_setting(conn, "api_key", ""),
            type="password",
            help="Leave blank to use the shared app key (with PIN if enabled).",
        )
        town = st.text_input("Town / City", value=get_setting(conn, "town", DEFAULT_TOWN))
        state = st.text_input("State", value=get_setting(conn, "state", DEFAULT_STATE))
        requester_name = st.text_input("Your Name (Comments / FOIA)", value=get_setting(conn, "requester_name", ""))
        custodian_email = st.text_input("Records Clerk Email", value=get_setting(conn, "custodian_email", ""))

    with st.expander("2. Fayetteville Portals & Bid Rule", expanded=False):
        council_url = st.text_input("BMA Minutes URL", value=get_setting(conn, "council_url", DEFAULT_COUNCIL_MINUTES_URL))
        council_agenda_url = st.text_input("BMA Agendas URL", value=get_setting(conn, "council_agenda_url", DEFAULT_COUNCIL_AGENDA_URL))
        school_url = st.text_input("School Board (FCS) URL", value=get_setting(conn, "school_url", DEFAULT_SCHOOL_URL))
        bid_threshold = st.number_input(
            "Competitive Bid Threshold ($)",
            min_value=1000,
            max_value=250000,
            value=int(get_setting(conn, "bid_threshold", "25000") or 25000),
            step=5000,
        )

    with st.expander("3. Email (SMTP) Setup", expanded=False):
        st.caption("Optional: send approved public records emails directly.")
        smtp_host = st.text_input("SMTP Host", value=get_setting(conn, "smtp_host", "smtp.gmail.com"))
        smtp_port = st.text_input("SMTP Port", value=get_setting(conn, "smtp_port", "587"))
        smtp_user = st.text_input("Your Email Address", value=get_setting(conn, "smtp_user", ""))
        smtp_pass = st.text_input("SMTP / App Password", value=get_setting(conn, "smtp_pass", ""), type="password")

    if st.button("💾 Save Settings", type="primary", use_container_width=True):
        for k, v in {
            "api_key": api_key_input.strip(),
            "town": town,
            "state": state,
            "requester_name": requester_name,
            "custodian_email": custodian_email,
            "council_url": council_url,
            "council_agenda_url": council_agenda_url,
            "school_url": school_url,
            "bid_threshold": str(bid_threshold),
            "smtp_host": smtp_host,
            "smtp_port": smtp_port,
            "smtp_user": smtp_user,
            "smtp_pass": smtp_pass,
        }.items():
            set_setting(conn, k, v)
        st.success("Settings saved.")

    if not st.session_state.get("show_first_visit_tutorial"):
        if st.button("🎓 Show Quick Guide", use_container_width=True):
            st.session_state["show_first_visit_tutorial"] = True
            st.rerun()

    st.divider()
    st.subheader("4. Backups & Exports")
    if Path(DB_PATH).exists():
        st.download_button(
            "⬇️ Backup Database (.db)",
            data=Path(DB_PATH).read_bytes(),
            file_name=f"civic_watchdog_backup_{datetime.now().strftime('%Y%m%d')}.db",
            mime="application/octet-stream",
            use_container_width=True,
        )
    df_exp_spend = pd.read_sql_query("SELECT * FROM spending ORDER BY meeting_date DESC", conn)
    if not df_exp_spend.empty:
        st.download_button(
            "⬇️ Export Spending (.csv)",
            data=df_exp_spend.to_csv(index=False).encode("utf-8"),
            file_name=f"{town.lower()}_spending_{datetime.now().strftime('%Y%m%d')}.csv",
            mime="text/csv",
            use_container_width=True,
        )
    df_exp_votes = pd.read_sql_query("SELECT * FROM votes ORDER BY meeting_date DESC", conn)
    if not df_exp_votes.empty:
        st.download_button(
            "⬇️ Export Votes (.csv)",
            data=df_exp_votes.to_csv(index=False).encode("utf-8"),
            file_name=f"{town.lower()}_votes_{datetime.now().strftime('%Y%m%d')}.csv",
            mime="text/csv",
            use_container_width=True,
        )

api_key, key_mode = resolve_active_api_key(conn)

# --- Clean Header & AI Status Badge ---
h_left, h_right = st.columns([4.2, 1.5])
h_left.title(f"🔍 {town}, {state} — Civic Watchdog")
with h_right:
    st.write("")
    if key_mode == "user":
        st.success("✅ AI Ready (Personal Key)")
    elif key_mode == "server":
        st.success("✅ AI Ready (Shared Key)")
    elif key_mode == "locked":
        st.warning("🔒 Enter PIN or Own Key")
    else:
        st.warning("🔑 Add Gemini API Key")

# --- Compact Dismissible First-Visit Guide ---
if st.session_state.get("show_first_visit_tutorial"):
    with st.container(border=True):
        g_col1, g_col2 = st.columns([5.2, 1.0])
        g_col1.markdown(
            "**Quick Start:** **1)** Enter the access PIN or your own Gemini API key in the sidebar if prompted • "
            "**2)** Scan Fayetteville portals or upload a PDF below and click **Auto-Analyze** • "
            "**3)** Browse **🏛️ BMA** and **🏫 School Board (FCS)** by year for briefings, spending charts, and votes • "
            "**4)** Use **📖 Civic Glossary** for unfamiliar terms or **📬 Open Records Queue** to draft requests."
        )
        if g_col2.button("Dismiss", key="dismiss_tutorial_btn", use_container_width=True):
            st.session_state["show_first_visit_tutorial"] = False
            st.rerun()

if st.session_state.get("flash_notice"):
    st.toast(st.session_state["flash_notice"])
    st.info(st.session_state.pop("flash_notice"))

tab_ingest, tab_bma, tab_school, tab_comments, tab_foia, tab_ask, tab_glossary = st.tabs([
    "🗂️ Scan & Ingest All",
    "🏛️ BMA (Mayor & Aldermen)",
    "🏫 School Board (FCS)",
    "🎙️ Draft Comment",
    "📬 Open Records Queue",
    "🔎 Ask the Record",
    "📖 Civic Glossary",
])

# ==========================================
# TAB 1: Scan, Batch Auto-Analyze & Upload
# ==========================================
with tab_ingest:
    col_portal, col_upload = st.columns([1.25, 1.0])

    with col_portal:
        with st.container(border=True):
            st.subheader("🌐 Portal Scanner & Direct Link")
            st.caption("Scan Fayetteville's BMA minutes/agendas and School Board portals, or analyze a single URL.")

            scan_b1, scan_b2 = st.columns([2.2, 1.0])
            run_all_scan = scan_b1.button("🔄 Scan All Fayetteville Portals", type="primary", use_container_width=True)
            clear_scan = scan_b2.button("Clear", use_container_width=True, disabled=not bool(st.session_state.get("discovered_links")))

            if run_all_scan:
                combined = []
                errors = []
                seen_batch = set()
                for label, p_url in [
                    ("City BMA Minutes", council_url),
                    ("City BMA Agendas", council_agenda_url),
                    ("City Schools (FCS)", school_url),
                ]:
                    if p_url and p_url.startswith("http"):
                        try:
                            for doc in discover_portal_documents(p_url, portal_label=label):
                                if doc["norm_url"] not in seen_batch:
                                    seen_batch.add(doc["norm_url"])
                                    combined.append(doc)
                        except Exception as exc:
                            errors.append(f"{label}: {exc}")
                st.session_state["discovered_links"] = combined
                if st.session_state.get("auto_analyze_on_scan"):
                    st.session_state["trigger_auto_batch"] = True
                for err in errors:
                    st.warning(err)

            if clear_scan:
                st.session_state.pop("discovered_links", None)
                st.session_state.pop("trigger_auto_batch", None)
                st.rerun()

            portal_choices = {}
            if council_url:
                portal_choices[f"City BMA Minutes ({council_url})"] = ("City BMA Minutes", council_url)
            if council_agenda_url:
                portal_choices[f"City BMA Agendas ({council_agenda_url})"] = ("City BMA Agendas", council_agenda_url)
            if school_url:
                portal_choices[f"City Schools ({school_url})"] = ("City Schools (FCS)", school_url)

            picked_label = st.selectbox(
                "Or scan a single portal",
                options=list(portal_choices.keys()) or ["Configure portal URLs in sidebar"],
            )
            direct_url = st.text_input("Or paste a direct PDF / Finalsite / Revize URL")

            if st.button("Fetch Selected Portal / URL"):
                try:
                    if direct_url.strip():
                        target_u = direct_url.strip()
                        dup_u = find_existing_meeting(conn, source_url=target_u)
                        if dup_u and not st.session_state.get("force_up", False):
                            st.warning(f"⚠️ Already analyzed: **{dup_u['body_name']} ({dup_u['meeting_date']})**.")
                        else:
                            part, c_hash, is_pdf, final_url = fetch_and_prepare_url(target_u)
                            if is_pdf or len(str(part)) > 300:
                                dup_h = find_existing_meeting(conn, content_hash=c_hash)
                                if dup_h and not st.session_state.get("force_up", False):
                                    st.warning(f"⚠️ Duplicate file already saved: **{dup_h['body_name']} ({dup_h['meeting_date']})**.")
                                elif not api_key:
                                    st.error("Enter the access PIN or your own Gemini API key in the sidebar first.")
                                else:
                                    with st.spinner("Downloading & analyzing document..."):
                                        analysis = analyze_content(api_key, town, state, part, body_hint=final_url)
                                        save_analysis(conn, final_url.split("/")[-1][:70], analysis, source_url=final_url, content_hash=c_hash)
                                        st.success(f"Saved: {analysis.body_name} ({analysis.meeting_date})")
                                        st.rerun()
                    elif picked_label in portal_choices:
                        p_tag, p_url = portal_choices[picked_label]
                        st.session_state["discovered_links"] = discover_portal_documents(p_url, portal_label=p_tag)
                        if st.session_state.get("auto_analyze_on_scan"):
                            st.session_state["trigger_auto_batch"] = True
                except Exception as e:
                    st.error(f"Could not fetch URL: {e}")

            if st.session_state.get("discovered_links"):
                st.divider()
                scan_years = sorted(
                    {item.get("year_hint", "") for item in st.session_state["discovered_links"] if item.get("year_hint")},
                    reverse=True,
                )
                opt_y, opt_c1, opt_c2 = st.columns([1.3, 1.3, 1.4])
                portal_year_filter = opt_y.selectbox(
                    "Scan Year",
                    options=["All Years"] + scan_years,
                    index=0,
                    label_visibility="collapsed",
                    key="portal_yr_sel",
                )
                hide_done = opt_c1.checkbox("Show only 🆕 new", value=False, key="hide_done_chk")
                auto_after_scan = opt_c2.checkbox(
                    "Auto-run on scans",
                    value=st.session_state.get("auto_analyze_on_scan", False),
                    key="auto_scan_chk",
                )
                st.session_state["auto_analyze_on_scan"] = auto_after_scan

                year_scoped_links = [
                    item for item in st.session_state["discovered_links"]
                    if portal_year_filter == "All Years" or item.get("year_hint") == portal_year_filter
                ]

                saved_rows = conn.execute(
                    "SELECT source_url, source_title, meeting_date, body_name, content_hash FROM meetings"
                ).fetchall()

                analyzed_urls = {normalize_url(r["source_url"]) for r in saved_rows if r["source_url"]}
                analyzed_titles = {normalize_label(r["source_title"]) for r in saved_rows if r["source_title"]}
                analyzed_hashes = {r["content_hash"] for r in saved_rows if r["content_hash"]}
                analyzed_date_body_pairs = {
                    (normalize_label(r["meeting_date"]), normalize_label(r["body_name"]))
                    for r in saved_rows if r["meeting_date"] and r["body_name"]
                }

                def is_already_analyzed(item: dict) -> bool:
                    if item.get("norm_url") and item["norm_url"] in analyzed_urls:
                        return True
                    norm_title = normalize_label(item.get("title") or "")
                    if norm_title and len(norm_title) > 8 and norm_title in analyzed_titles:
                        return True
                    if item.get("content_hash") and item["content_hash"] in analyzed_hashes:
                        return True
                    hint = normalize_label(item.get("date_hint") or "")
                    portal_l = normalize_label(item.get("portal") or "")
                    if hint:
                        for saved_date, saved_body in analyzed_date_body_pairs:
                            if hint in saved_date and (
                                ("bma" in portal_l and ("mayor" in saved_body or "alderman" in saved_body or "bma" in saved_body))
                                or ("school" in portal_l and ("school" in saved_body or "board of education" in saved_body))
                            ):
                                return True
                    return False

                new_items = [
                    item for item in year_scoped_links
                    if not is_already_analyzed(item)
                ]

                act_col1, act_col2 = st.columns([2.0, 1.4])
                act_col1.caption(f"{len(year_scoped_links)} matching • **{len(new_items)} unanalyzed**")
                run_batch = act_col2.button(
                    f"⚡ Auto-Analyze ({len(new_items)})",
                    type="primary",
                    disabled=(len(new_items) == 0),
                    use_container_width=True,
                    key="btn_batch_new",
                )

                trigger_batch = run_batch or st.session_state.pop("trigger_auto_batch", False)
                if trigger_batch and new_items:
                    if not api_key:
                        st.error("Enter the access PIN or your own Gemini API key in the sidebar first.")
                    else:
                        prog = st.progress(0.0, text="Starting batch analysis...")
                        status_box = st.empty()
                        analyzed_count = 0
                        skipped_count = 0
                        allow_re = st.session_state.get("force_up", False)

                        for i, item in enumerate(new_items):
                            pct = (i + 1) / len(new_items)
                            prog.progress(pct, text=f"Step {i + 1} of {len(new_items)}: {item['title'][:50]}...")
                            status_box.info(f"Reading **[{item['portal']}]** {item['title']}...")
                            try:
                                part, c_hash, _, final_u = fetch_and_prepare_url(item["url"])
                                dup_h = find_existing_meeting(conn, content_hash=c_hash, source_url=final_u)
                                if dup_h and not allow_re:
                                    skipped_count += 1
                                else:
                                    analysis = analyze_content(api_key, town, state, part, body_hint=f"{item['portal']} ({item['url']})")
                                    save_analysis(conn, item["title"], analysis, source_url=final_u, content_hash=c_hash)
                                    analyzed_count += 1
                            except Exception as exc:
                                skipped_count += 1
                                status_box.error(f"Skipped '{item['title'][:40]}': {exc}")

                            if i < len(new_items) - 1:
                                time.sleep(1.5)

                        prog.progress(1.0, text="Batch complete")
                        status_box.success(f"Batch complete: **{analyzed_count}** analyzed, **{skipped_count}** skipped.")
                        st.rerun()

                links_to_show = [
                    item for item in year_scoped_links
                    if not (hide_done and is_already_analyzed(item))
                ]
                with st.container(height=290):
                    for idx, item in enumerate(links_to_show):
                        already = is_already_analyzed(item)
                        status_tag = "✅ Analyzed" if already else "🆕 NEW"
                        yr_badge = f" `[{item['year_hint']}]`" if item.get("year_hint") else ""
                        date_note = f" *({item['date_hint']})*" if item.get("date_hint") else ""
                        c1, c2 = st.columns([4.2, 1.2])
                        c1.markdown(f"`{status_tag}`{yr_badge} **[{item['portal']}]** [{item['title']}]({item['url']}){date_note}")
                        if c2.button("Re-run" if already else "Analyze", key=f"dl_{idx}", disabled=(already and not st.session_state.get("force_up", False))):
                            if not api_key:
                                st.error("Enter the access PIN or your own Gemini API key in the sidebar first.")
                            else:
                                with st.spinner(f"Analyzing {item['title']}..."):
                                    part, c_hash, _, final_u = fetch_and_prepare_url(item["url"])
                                    dup_h = find_existing_meeting(conn, content_hash=c_hash, source_url=final_u)
                                    if dup_h and not st.session_state.get("force_up", False):
                                        st.warning(f"Already saved as {dup_h['body_name']} ({dup_h['meeting_date']}).")
                                    else:
                                        analysis = analyze_content(api_key, town, state, part, body_hint=f"{item['portal']} ({item['url']})")
                                        save_analysis(conn, item["title"], analysis, source_url=final_u, content_hash=c_hash)
                                        st.success(f"Saved {analysis.body_name} ({analysis.meeting_date})")
                                        st.rerun()

    with col_upload:
        with st.container(border=True):
            st.subheader("📤 Upload PDF or Paste Text")
            st.caption("Analyze a local agenda/minutes PDF or paste text directly.")
            uploaded_pdf = st.file_uploader("Upload PDF packet", type=["pdf"])
            force_upload = st.checkbox("Allow re-analyzing duplicates", value=False, key="force_up")

            if uploaded_pdf and st.button("Analyze Uploaded PDF", type="primary"):
                if not api_key:
                    st.error("Enter the access PIN or your own Gemini API key in the sidebar first.")
                else:
                    raw_bytes = uploaded_pdf.read()
                    c_hash = compute_hash(raw_bytes)
                    dup = find_existing_meeting(conn, content_hash=c_hash)
                    if dup and not force_upload:
                        st.warning(
                            f"⚠️ Duplicate blocked: Already analyzed as **{dup['body_name']} ({dup['meeting_date']})**."
                        )
                    else:
                        with st.spinner("Reading packet, extracting votes & tracking spending..."):
                            safe_name = f"{int(datetime.now().timestamp())}_{uploaded_pdf.name}"
                            saved_path = UPLOAD_DIR / safe_name
                            saved_path.write_bytes(raw_bytes)

                            pdf_part = types.Part.from_bytes(data=raw_bytes, mime_type="application/pdf")
                            analysis = analyze_content(api_key, town, state, pdf_part, body_hint=uploaded_pdf.name)
                            save_analysis(
                                conn,
                                uploaded_pdf.name,
                                analysis,
                                local_pdf_path=str(saved_path),
                                content_hash=c_hash,
                            )
                            st.success(f"Saved: {analysis.body_name} ({analysis.meeting_date})")
                            st.rerun()

            pasted_text = st.text_area("Or paste agenda / minutes text", height=120, placeholder="Paste text from a packet or minutes page...")
            if pasted_text and st.button("Analyze Pasted Text"):
                if not api_key:
                    st.error("Enter the access PIN or your own Gemini API key in the sidebar first.")
                else:
                    c_hash = compute_hash(pasted_text)
                    dup = find_existing_meeting(conn, content_hash=c_hash)
                    if dup and not force_upload:
                        st.warning(f"⚠️ Duplicate blocked: Already saved under **{dup['body_name']} ({dup['meeting_date']})**.")
                    else:
                        with st.spinner("Analyzing text..."):
                            analysis = analyze_content(api_key, town, state, pasted_text)
                            save_analysis(
                                conn,
                                f"Manual Paste ({datetime.now().strftime('%Y-%m-%d')})",
                                analysis,
                                content_hash=c_hash,
                            )
                            st.success(f"Saved: {analysis.body_name} ({analysis.meeting_date})")
                            st.rerun()

    st.divider()
    render_body_workspace(
        conn=conn,
        api_key=api_key,
        town=town,
        state=state,
        body_key="all",
        section_label="All Bodies Combined",
        bid_threshold=int(bid_threshold),
        force_upload=st.session_state.get("force_up", False),
        archive_expanded_default=False,
    )

# ==========================================
# TAB 2: Board of Mayor & Aldermen (BMA)
# ==========================================
with tab_bma:
    render_body_workspace(
        conn=conn,
        api_key=api_key,
        town=town,
        state=state,
        body_key="bma",
        section_label="Board of Mayor & Aldermen",
        bid_threshold=int(bid_threshold),
        force_upload=st.session_state.get("force_up", False),
        archive_expanded_default=True,
    )

# ==========================================
# TAB 3: Fayetteville City Schools (FCS)
# ==========================================
with tab_school:
    render_body_workspace(
        conn=conn,
        api_key=api_key,
        town=town,
        state=state,
        body_key="school",
        section_label="School Board (FCS)",
        bid_threshold=int(bid_threshold),
        force_upload=st.session_state.get("force_up", False),
        archive_expanded_default=True,
    )

# ==========================================
# TAB 4: Draft Public Comments
# ==========================================
with tab_comments:
    st.subheader("🎙️ Draft a Fact-Backed Public Comment")
    st.caption("Fayetteville City Schools public comment periods are capped at 15 minutes total—concise 2-minute remarks work best.")
    c_topic = st.text_input(
        "Agenda Item or Issue",
        value=st.session_state.get("prefill_comment_topic", ""),
        placeholder="e.g., Proposed consulting contract or budget amendment",
    )
    c_stance = st.text_area(
        "Your Position & Questions",
        value=st.session_state.get("prefill_comment_stance", ""),
        placeholder="e.g., Ask whether competitive bids were sought and how this affects classrooms or taxpayers.",
    )
    c_minutes = st.slider("Speaking Time Limit (minutes)", 1, 5, 2)

    if st.button("Draft Spoken Comment", type="primary"):
        if not api_key or not c_topic:
            st.error("Provide a valid PIN or Gemini API key and an agenda item or issue.")
        else:
            votes_ctx = [dict(r) for r in conn.execute("SELECT meeting_date, body_name, official_name, motion_summary, vote FROM votes ORDER BY meeting_date DESC LIMIT 50").fetchall()]
            spend_ctx = [dict(r) for r in conn.execute("SELECT meeting_date, body_name, vendor, amount_usd, purpose FROM spending ORDER BY meeting_date DESC LIMIT 50").fetchall()]
            target_words = c_minutes * 130
            prompt = f"""
            Write a clear, respectful, firm public comment for a resident speaking at a {town}, {state} public meeting.
            Speaker Name: {requester_name or '[Resident Name]'}
            Topic: {c_topic}
            Stance: {c_stance}
            Target Length: ~{target_words} words ({c_minutes} minutes spoken aloud).

            Cite exact dates, dollar amounts, vendor names, or past votes from the town's local record below ONLY where directly relevant (never invent figures):
            Tracked Spending: {json.dumps(spend_ctx)}
            Tracked Votes: {json.dumps(votes_ctx)}
            """
            with st.spinner("Cross-referencing local database and drafting remarks..."):
                res = run_gemini_text(api_key=api_key, contents=prompt)
                st.session_state["draft_comment"] = res.text

    if st.session_state.get("draft_comment"):
        st.text_area("Review & Edit Your Remarks", value=st.session_state["draft_comment"], height=280)

# ==========================================
# TAB 5: Open Records (TPRA / FOIA) Queue
# ==========================================
with tab_foia:
    col_draft, col_queue = st.columns([1, 1.3])

    with col_draft:
        with st.container(border=True):
            st.subheader("📝 Stage a Public Records Request")
            foia_to = st.text_input("Records Custodian Email", value=custodian_email)
            foia_records = st.text_area(
                "Records Requested",
                value=st.session_state.get("prefill_foia_records", ""),
                height=150,
                placeholder="e.g., Invoices, contracts, bid documents, or emails related to...",
            )
            followup_days = st.number_input(
                "Follow-up reminder (days)",
                min_value=1,
                max_value=30,
                value=7,
            )

            if st.button("Generate & Stage Draft", type="primary", use_container_width=True):
                if not api_key or not foia_records:
                    st.error("Provide a valid PIN or Gemini API key and describe the records requested.")
                else:
                    tpra_note = (
                        "Cite the Tennessee Public Records Act (T.C.A. § 10-7-503 et seq.), including the 7-business-day response requirement under T.C.A. § 10-7-503(a)(2)(B), and note that the requester is a Tennessee citizen."
                        if state.strip().lower() in ("tennessee", "tn")
                        else f"Cite {state}'s specific open records / public records statute accurately."
                    )
                    prompt = f"""
                    Draft a formal public records request for {town}, {state}.
                    {tpra_note}
                    Requester Name: {requester_name or '[Your Name], Tennessee Citizen'}
                    Records Requested: {foia_records}
                    Specify preference for electronic delivery (PDF/CSV via email) to avoid copying charges under the state Schedule of Reasonable Charges, and request advance itemized notice if any labor/copying fees exceed $25.
                    Return ONLY the plain-text email body.
                    """
                    with st.spinner("Drafting public records request..."):
                        body = run_gemini_text(api_key=api_key, contents=prompt).text
                        due = (datetime.now() + timedelta(days=int(followup_days))).strftime("%Y-%m-%d")
                        conn.execute(
                            """INSERT INTO outbound_queue (action_type, recipient_email, subject, body, status, followup_due_date, created_at)
                               VALUES (?, ?, ?, ?, 'PENDING_APPROVAL', ?, ?)""",
                            ("FOIA_INITIAL", foia_to, f"Public Records Request — {foia_records[:45]}", body, due, datetime.now().isoformat()),
                        )
                        conn.commit()
                        st.session_state.pop("prefill_foia_records", None)
                        st.success("Staged in Approval Queue.")
                        st.rerun()

    with col_queue:
        st.subheader("🔒 Approval Queue & Tracker")
        items = conn.execute("SELECT * FROM outbound_queue ORDER BY id DESC").fetchall()
        if not items:
            st.info("No drafts staged yet. Nothing is sent without your explicit approval.")

        today_str = datetime.now().strftime("%Y-%m-%d")
        for item in items:
            is_overdue = item["status"] == "SENT" and item["followup_due_date"] <= today_str
            badge = (
                "🟡 PENDING APPROVAL"
                if item["status"] == "PENDING_APPROVAL"
                else ("🔴 FOLLOW-UP DUE" if is_overdue else "🟢 SENT")
                if item["status"] == "SENT"
                else "✅ CLOSED"
            )
            with st.expander(f"#{item['id']} | {badge} — {item['subject']}", expanded=(item["status"] == "PENDING_APPROVAL" or is_overdue)):
                if item["status"] == "PENDING_APPROVAL":
                    ed_to = st.text_input("To", value=item["recipient_email"], key=f"to_{item['id']}")
                    ed_subj = st.text_input("Subject", value=item["subject"], key=f"sub_{item['id']}")
                    ed_body = st.text_area("Email Body", value=item["body"], height=230, key=f"body_{item['id']}")
                    confirm = st.checkbox("I have reviewed this text and authorize sending.", key=f"chk_{item['id']}")

                    b1, b2, b3 = st.columns(3)
                    if b1.button("🚀 Send via SMTP", key=f"send_{item['id']}", disabled=not confirm):
                        try:
                            send_smtp_email(conn, ed_to, ed_subj, ed_body)
                            conn.execute(
                                "UPDATE outbound_queue SET recipient_email=?, subject=?, body=?, status='SENT', sent_at=? WHERE id=?",
                                (ed_to, ed_subj, ed_body, datetime.now().isoformat(), item["id"]),
                            )
                            conn.commit()
                            st.success("Sent.")
                            st.rerun()
                        except Exception as e:
                            st.error(str(e))

                    if b2.button("✔️ Mark Sent", key=f"man_{item['id']}", disabled=not confirm):
                        conn.execute(
                            "UPDATE outbound_queue SET recipient_email=?, subject=?, body=?, status='SENT', sent_at=? WHERE id=?",
                            (ed_to, ed_subj, ed_body, datetime.now().isoformat(), item["id"]),
                        )
                        conn.commit()
                        st.rerun()

                    if b3.button("🗑️ Discard", key=f"del_{item['id']}"):
                        conn.execute("DELETE FROM outbound_queue WHERE id=?", (item["id"],))
                        conn.commit()
                        st.rerun()
                else:
                    st.caption(f"To: {item['recipient_email']} • Sent: {item['sent_at'][:10] if item['sent_at'] else 'N/A'} • Follow-up: {item['followup_due_date']}")
                    st.code(item["body"], language=None)
                    f1, f2 = st.columns(2)
                    if item["status"] == "SENT" and f1.button("📨 Stage Follow-Up", key=f"fu_{item['id']}"):
                        fu_prompt = f"""
                        Draft a polite, firm statutory follow-up email for an open public records request in {town}, {state} originally sent on {item['sent_at'][:10]}.
                        Original Subject: {item['subject']}
                        Original Request:
                        {item['body']}
                        Reference the statutory response timeline (e.g., T.C.A. § 10-7-503(a)(2)(B) if Tennessee) and ask for a status update and estimated delivery date. Output ONLY the email body.
                        """
                        fu_body = run_gemini_text(api_key=api_key, contents=fu_prompt).text
                        next_due = (datetime.now() + timedelta(days=5)).strftime("%Y-%m-%d")
                        conn.execute(
                            """INSERT INTO outbound_queue (action_type, recipient_email, subject, body, status, followup_due_date, created_at)
                               VALUES ('FOIA_FOLLOWUP', ?, ?, ?, 'PENDING_APPROVAL', ?, ?)""",
                            (item["recipient_email"], f"Re: {item['subject']} (Status Follow-Up)", fu_body, next_due, datetime.now().isoformat()),
                        )
                        conn.commit()
                        st.rerun()

                    if item["status"] == "SENT" and f2.button("✅ Close (Received)", key=f"cls_{item['id']}"):
                        conn.execute("UPDATE outbound_queue SET status='CLOSED' WHERE id=?", (item["id"],))
                        conn.commit()
                        st.rerun()

# ==========================================
# TAB 6: Ask the Record (Archive Q&A)
# ==========================================
with tab_ask:
    st.subheader(f"🔎 Ask the {town} Record")
    st.caption("Ask plain-English questions across analyzed BMA and School Board briefings, spending items, and votes.")

    ask_years_rows = conn.execute("SELECT meeting_date, meeting_year, source_title, created_at FROM meetings").fetchall()
    ask_year_list = sorted(
        {
            (r["meeting_year"] or "").strip() or extract_year_from_text(r["meeting_date"], r["source_title"], r["created_at"])
            for r in ask_years_rows
        },
        reverse=True,
    )
    ask_yr_col, _ = st.columns([1.4, 3.6])
    ask_selected_year = ask_yr_col.selectbox(
        "Scope Question to Year",
        options=["All Years"] + [y for y in ask_year_list if y],
        index=0,
        key="ask_yr_sel",
    )

    s_q1, s_q2, s_q3 = st.columns(3)
    yr_label_txt = f" in {ask_selected_year}" if ask_selected_year != "All Years" else ""
    if s_q1.button("💡 Biggest spending items", use_container_width=True):
        st.session_state["ask_q_input"] = f"What are the largest spending items{yr_label_txt}, and for what purpose?"
    if s_q2.button("💡 Any red-flag alerts?", use_container_width=True):
        st.session_state["ask_q_input"] = f"Summarize all watchdog alerts and potential red flags{yr_label_txt}."
    if s_q3.button("💡 Recent recorded votes", use_container_width=True):
        st.session_state["ask_q_input"] = f"List recorded votes by official and how they voted{yr_label_txt}."

    question = st.text_input(
        "Your Question",
        value=st.session_state.get("ask_q_input", ""),
        placeholder="Ask anything about local spending, votes, zoning, contracts, or grants...",
    )
    if st.button("Search Local Archive", type="primary"):
        if not api_key or not question.strip():
            st.error("Provide a valid PIN or Gemini API key and a question.")
        else:
            ay_clause, ay_params = year_sql_filter(ask_selected_year, alias="m")
            m_ctx = [
                dict(r)
                for r in conn.execute(
                    f"SELECT m.meeting_date, m.meeting_year, m.body_name, m.source_title, m.source_url, m.executive_summary, m.alerts_json FROM meetings m WHERE {ay_clause} ORDER BY m.meeting_date DESC LIMIT 40",
                    ay_params,
                ).fetchall()
            ]
            s_ctx = [
                dict(r)
                for r in conn.execute(
                    f"SELECT s.meeting_date, s.meeting_year, s.body_name, s.vendor, s.amount_usd, s.purpose, s.funding_source, s.page_number FROM spending s LEFT JOIN meetings m ON s.meeting_id = m.id WHERE {ay_clause} ORDER BY s.meeting_date DESC LIMIT 200",
                    ay_params,
                ).fetchall()
            ]
            v_ctx = [
                dict(r)
                for r in conn.execute(
                    f"SELECT v.meeting_date, v.meeting_year, v.body_name, v.official_name, v.motion_summary, v.vote, v.page_number FROM votes v LEFT JOIN meetings m ON v.meeting_id = m.id WHERE {ay_clause} ORDER BY v.meeting_date DESC LIMIT 250",
                    ay_params,
                ).fetchall()
            ]

            if not m_ctx:
                st.warning(f"No meetings found in the database{yr_label_txt}. Scan or upload a packet in **🗂️ Scan & Ingest All** first.")
            else:
                q_prompt = f"""
                Answer the user's question strictly using ONLY the local {town}, {state} municipal archive provided below (Year filter: {ask_selected_year}).
                If the answer is not in the archive, clearly state what records are missing rather than guessing.
                For every fact, dollar figure, or vote you mention, cite the exact Meeting Date, Body Name, and Page Number (and include markdown links if source_url is available).

                Question: {question}

                Meetings Archive: {json.dumps(m_ctx)}
                Spending Archive: {json.dumps(s_ctx)}
                Votes Archive: {json.dumps(v_ctx)}
                """
                with st.spinner("Searching local archive..."):
                    ans = run_gemini_text(api_key=api_key, contents=q_prompt)
                    st.session_state["ask_record_answer"] = ans.text

    if st.session_state.get("ask_record_answer"):
        st.markdown(st.session_state["ask_record_answer"])

# ==========================================
# TAB 7: Civic Glossary & Term Explainer
# ==========================================
with tab_glossary:
    st.subheader("📖 Civic, Budget & Zoning Glossary")
    st.caption("Plain-English definitions for common terms in city and school board packets.")

    g_search = st.text_input("Filter glossary", placeholder="Filter by 'grant', 'zoning', 'bond', 'sole-source', 'ordinance'...")
    g_q = g_search.strip().lower()
    matching_terms = [
        (term, desc)
        for term, desc in CIVIC_GLOSSARY.items()
        if not g_q or g_q in term.lower() or g_q in desc.lower()
    ]
    for term, desc in matching_terms:
        st.markdown(f"**{term}** — {desc}")

    st.divider()
    st.subheader("🤖 Explain Any Unfamiliar Term or Code")
    ex1, ex2 = st.columns(2)
    if ex1.button("Example: 'Zoning variance vs. rezoning'", use_container_width=True):
        st.session_state["glossary_custom_term"] = "Zoning variance vs. rezoning"
    if ex2.button("Example: 'Sole-source contract'", use_container_width=True):
        st.session_state["glossary_custom_term"] = "Sole-source contract"

    custom_term = st.text_input(
        "Term, zoning code, or phrase",
        value=st.session_state.get("glossary_custom_term", ""),
        placeholder="e.g., R-2 zoning, Title I, enterprise fund, easement...",
    )
    if st.button("Explain Term", type="primary", key="glossary_explain_btn"):
        if not custom_term.strip():
            st.warning("Enter a term or phrase above.")
        elif not api_key:
            st.error("Enter the access PIN or your own Gemini API key in the sidebar first.")
        else:
            with st.spinner("Generating plain-English explanation..."):
                exp_res = run_gemini_text(
                    api_key=api_key,
                    contents=(
                        f"You are explaining local government, school board, zoning, or public finance terminology "
                        f"for a resident in {town}, {state}. Explain '{custom_term}' clearly in plain English: "
                        f"1) What it means in everyday language, 2) Why it matters to residents/taxpayers, and "
                        f"3) What to look for in meeting agendas or minutes."
                    ),
                )
                st.session_state["glossary_explanation"] = exp_res.text

    if st.session_state.get("glossary_explanation"):
        st.markdown(st.session_state["glossary_explanation"])