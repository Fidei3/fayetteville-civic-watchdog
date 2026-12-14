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
    body_name: str = Field(description="e.g., Board of Mayor and Aldermen, Fayetteville City Schools Board of Education")
    executive_summary: str
    key_alerts: list[WatchdogAlert] = Field(
        description="Red flags: no-bid/sole-source contracts, fee/tax hikes, zoning variances, budget amendments, debt, executive sessions"
    )
    spending_items: list[SpendingItem]
    votes: list[VoteRecord]

# ==========================================
# 2. Local SQLite Database & Migrations
# ==========================================
DB_PATH = "civic_watchdog.db"
UPLOAD_DIR = Path("saved_packets")
UPLOAD_DIR.mkdir(exist_ok=True)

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
            "source_url": "TEXT DEFAULT ''",
            "local_pdf_path": "TEXT DEFAULT ''",
            "content_hash": "TEXT DEFAULT ''",
        },
    )
    ensure_columns(cur, "votes", {"page_number": "INTEGER DEFAULT 1", "exact_quote": "TEXT DEFAULT ''"})
    ensure_columns(cur, "spending", {"page_number": "INTEGER DEFAULT 1", "exact_quote": "TEXT DEFAULT ''"})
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

# ==========================================
# 3. Body Classification & Helpers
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

            seen_urls.add(norm_url)
            discovered.append({
                "portal": portal_label or urlparse(portal_url).netloc,
                "title": display_title[:110],
                "url": full_url,
                "norm_url": norm_url,
                "date_hint": doc_date_hint,
            })

    def sort_priority(item):
        t = f"{item['title']} {item['url']} {item['date_hint']}"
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
        raise ValueError("Gemini API key is missing.")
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
    2. Flag any no-bid/sole-source contracts, budget amendments, tax/rate increases, rezoning, debt issuance, grant conditions, or executive sessions.
    3. Extract every dollar appropriation, disbursement total, grant, contract, or expenditure item.
    4. Extract every roll-call or recorded vote by official name (including motion maker/seconder votes when recorded). If this is an upcoming agenda with no votes yet, return an empty list for votes.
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
    cur = conn.cursor()
    alerts_payload = [a.model_dump() for a in analysis.key_alerts]
    cur.execute(
        """INSERT INTO meetings
           (meeting_date, body_name, source_title, source_url, local_pdf_path, content_hash, executive_summary, alerts_json, created_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            analysis.meeting_date,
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
            """INSERT INTO votes (meeting_id, meeting_date, body_name, official_name, motion_summary, vote, page_number, exact_quote)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                meeting_id,
                analysis.meeting_date,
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
            """INSERT INTO spending (meeting_id, meeting_date, body_name, vendor, amount_usd, purpose, funding_source, page_number, exact_quote)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                meeting_id,
                analysis.meeting_date,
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
# 7. Reusable Body Workspace & Glossary UI
# ==========================================
def render_inline_jargon_helper(api_key: str, town: str, state: str, key_prefix: str):
    with st.expander("💡 Quick Term Explainer (Grants, Zoning Codes, Contracts & More)"):
        preset = st.selectbox(
            "Pick a common civic term",
            ["-- Select a term --"] + list(CIVIC_GLOSSARY.keys()),
            key=f"{key_prefix}_preset",
        )
        if preset != "-- Select a term --":
            st.info(f"**{preset}:** {CIVIC_GLOSSARY[preset]}")

        custom_q = st.text_input(
            "Or ask what a specific phrase from an agenda/minutes means",
            placeholder="e.g., What does 'R-2 zoning with PUD overlay' or 'Title I carryover' mean?",
            key=f"{key_prefix}_custom_q",
        )
        ans_key = f"{key_prefix}_custom_ans"
        if st.button("Explain Term", key=f"{key_prefix}_btn"):
            if not custom_q.strip():
                st.warning("Type a term or phrase above.")
            elif not api_key:
                st.info("Add your Gemini API key in the sidebar for custom term explanations—or pick a term from the dropdown above for an instant offline definition.")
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
):
    render_inline_jargon_helper(api_key, town, state, key_prefix=f"inline_{body_key}")

    b_clause, b_params = body_sql_filter(body_key, alias="m")
    total_body_meetings = conn.execute(
        f"SELECT COUNT(*) AS c FROM meetings m WHERE {b_clause}",
        b_params,
    ).fetchone()["c"]

    with st.expander(f"📌 {section_label} — Meeting Briefings ({total_body_meetings} total)", expanded=True):
        hdr_col, sort_col, exp_col = st.columns([2.6, 1.2, 1.0])
        hdr_col.caption("Filter briefings below, or use the mode selector on the right to expand/collapse individual meeting cards.")
        sort_choice = sort_col.selectbox(
            "Sort by",
            ["Most Recently Analyzed", "Meeting Date (Newest)"],
            label_visibility="collapsed",
            key=f"sort_{body_key}",
        )
        expand_mode = exp_col.selectbox(
            "Expand mode",
            ["Top Only", "Expand All", "Collapse All"],
            label_visibility="collapsed",
            key=f"exp_{body_key}",
        )

        f_col1, f_col2 = st.columns([3.4, 1.2])
        briefing_search = f_col1.text_input(
            "Search briefings",
            placeholder=f"Search {section_label} briefings by keyword, zoning code, grant, vendor, or date...",
            label_visibility="collapsed",
            key=f"bsearch_{body_key}",
        )
        only_with_alerts = f_col2.checkbox("⚠️ Only w/ alerts", value=False, key=f"alertonly_{body_key}")

        order_clause = "m.id DESC" if sort_choice == "Most Recently Analyzed" else "m.meeting_date DESC, m.id DESC"
        ordered_meetings = conn.execute(
            f"SELECT m.* FROM meetings m WHERE {b_clause} ORDER BY {order_clause}",
            b_params,
        ).fetchall()

        search_q = briefing_search.strip().lower()
        filtered_meetings = []
        for m in ordered_meetings:
            alerts_raw = json.loads(m["alerts_json"] or "[]")
            if only_with_alerts and len(alerts_raw) == 0:
                continue
            if search_q:
                haystack = " ".join([
                    m["meeting_date"] or "",
                    m["body_name"] or "",
                    m["source_title"] or "",
                    m["executive_summary"] or "",
                    m["alerts_json"] or "",
                ]).lower()
                if search_q not in haystack:
                    continue
            filtered_meetings.append(m)

        st.caption(f"Showing **{len(filtered_meetings)}** of **{len(ordered_meetings)}** {section_label} briefings")

        if not filtered_meetings:
            st.info(f"No {section_label} briefings match yet. Scan or upload a packet in **🗂️ Scan & Ingest All**.")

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
                top_meta, top_del = st.columns([5, 1.3])
                with top_meta:
                    if m["source_url"]:
                        st.caption(f"🔗 Source Document: [{m['source_title']}]({m['source_url']}) | Analyzed: {m['created_at'][:16].replace('T', ' ')}")
                    else:
                        st.caption(f"📄 Source: {m['source_title']} | Analyzed: {m['created_at'][:16].replace('T', ' ')}")
                with top_del:
                    if st.button("🗑️ Delete Meeting", key=f"ask_del_{body_key}_{m['id']}", use_container_width=True):
                        st.session_state[f"confirm_del_{m['id']}"] = True

                if st.session_state.get(f"confirm_del_{m['id']}"):
                    st.error(
                        f"Permanently delete **{m['body_name']} ({m['meeting_date']})** along with its **{spend_cnt} spending row(s)** and **{vote_cnt} vote record(s)**?"
                    )
                    dc1, dc2, _ = st.columns([1.4, 1, 3])
                    if dc1.button("✅ Yes, Delete Everything", key=f"yes_del_{body_key}_{m['id']}", type="primary"):
                        delete_meeting(conn, m["id"])
                        st.session_state.pop(f"confirm_del_{m['id']}", None)
                        st.session_state.pop(f"preview_{m['id']}", None)
                        st.rerun()
                    if dc2.button("Cancel", key=f"no_del_{body_key}_{m['id']}"):
                        st.session_state.pop(f"confirm_del_{m['id']}", None)
                        st.rerun()

                st.write(m["executive_summary"])

                if alerts:
                    st.markdown("**⚠️ Watchdog Alerts:**")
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
                            link_label = f"Jump to {section} (Page {page_num}) ↗"
                            st.warning(f"**[{section} • p. {page_num}]** {summary} — **[{link_label}]({deep_url})**{quote_line}")
                        else:
                            st.warning(f"**[{section} • p. {page_num}]** {summary}{quote_line}")

                        qa1, qa2, qa3, _ = st.columns([1.4, 1.5, 1.2, 2.5])
                        if qa1.button("🎙️ Pre-fill Comment", key=f"ac_com_{body_key}_{m['id']}_{a_idx}"):
                            st.session_state["prefill_comment_topic"] = f"{m['body_name']} ({m['meeting_date']}) — {section}: {summary[:90]}"
                            st.session_state["prefill_comment_stance"] = (
                                f"Regarding {section} (page {page_num} of {m['source_title']}): \"{quote_txt}\". "
                                f"Requesting full transparency, competitive bidding/justification, and taxpayer accountability before final approval."
                            )
                            st.session_state["flash_notice"] = "✅ Pre-filled Public Comment! Open **🎙️ Draft Comment** to generate your remarks."
                            st.rerun()

                        if qa2.button("📬 Pre-fill Open Records", key=f"ac_foia_{body_key}_{m['id']}_{a_idx}"):
                            st.session_state["prefill_foia_records"] = (
                                f"All contracts, invoices, bid tabulations, vendor proposals, budget worksheets, and staff email correspondence "
                                f"related to {section} ({summary}) referenced on page {page_num} of the {m['meeting_date']} {m['body_name']} document "
                                f"(\"{quote_txt}\")."
                            )
                            st.session_state["flash_notice"] = "✅ Pre-filled Open Records Request! Open **📬 Open Records Queue** to stage it."
                            st.rerun()

                        if m["local_pdf_path"] and Path(m["local_pdf_path"]).exists():
                            if qa3.button(f"📖 Open p. {page_num}", key=f"pdf_{body_key}_{m['id']}_{a_idx}"):
                                st.session_state[f"preview_{m['id']}"] = page_num

                    preview_page = st.session_state.get(f"preview_{m['id']}")
                    if preview_page and m["local_pdf_path"] and Path(m["local_pdf_path"]).exists():
                        st.markdown(f"**📄 Viewing `{m['source_title']}` — Page {preview_page}:**")
                        if st.button("✖ Close PDF Preview", key=f"close_pdf_{body_key}_{m['id']}"):
                            del st.session_state[f"preview_{m['id']}"]
                            st.rerun()
                        render_local_pdf_at_page(m["local_pdf_path"], preview_page)

    st.divider()
    st.subheader(f"🚨 {section_label} — Repeat-Vendor & Contract-Splitting Radar")
    df_all_spend = pd.read_sql_query(
        f"""
        SELECT s.vendor, s.amount_usd, s.meeting_date, s.body_name, s.purpose
        FROM spending s
        LEFT JOIN meetings m ON s.meeting_id = m.id
        WHERE s.amount_usd > 0 AND ({b_clause})
        """,
        conn,
        params=b_params,
    )
    if not df_all_spend.empty:
        df_all_spend["norm_vendor"] = df_all_spend["vendor"].str.strip().str.upper()
        rollup_rows = []
        for _, grp in df_all_spend.groupby("norm_vendor"):
            payments = len(grp)
            total_amt = grp["amount_usd"].sum()
            max_single = grp["amount_usd"].max()
            display_v = grp["vendor"].iloc[0]
            dates_str = ", ".join(sorted(set(grp["meeting_date"].astype(str))))
            is_split_flag = payments >= 2 and max_single < bid_threshold and total_amt >= bid_threshold
            status_flag = "🔴 POTENTIAL SPLIT (> Threshold)" if is_split_flag else ("🟠 Repeat Vendor" if payments >= 2 else "⚪ Single Item")
            rollup_rows.append({
                "Flag": status_flag,
                "Vendor / Recipient": display_v,
                "Payments": payments,
                "Cumulative Total": total_amt,
                "Largest Single Item": max_single,
                "Meetings": dates_str,
            })
        df_rollup = pd.DataFrame(rollup_rows).sort_values(by=["Payments", "Cumulative Total"], ascending=[False, False])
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
        st.info(f"No {section_label} spending items recorded yet.")

    st.divider()
    col_m, col_v = st.columns(2)

    with col_m:
        st.subheader(f"💵