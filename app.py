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

MONTH_NAME_TO_NUM = {
    "january": 1, "jan": 1,
    "february": 2, "feb": 2,
    "march": 3, "mar": 3,
    "april": 4, "apr": 4,
    "may": 5,
    "june": 6, "jun": 6,
    "july": 7, "jul": 7,
    "august": 8, "aug": 8,
    "september": 9, "sep": 9, "sept": 9,
    "october": 10, "oct": 10,
    "november": 11, "nov": 11,
    "december": 12, "dec": 12,
}

CIVIC_GLOSSARY = {
    "Grant": "Money awarded to a city or school district (often by a state or federal agency or foundation) for a specific purpose. Grants frequently require matching local funds, strict reporting, or time-limited spending—meaning programs can face funding cliffs when the grant expires.",
    "Zoning Code": "Local laws dividing town land into districts (such as residential, commercial, industrial, or agricultural) that control what can be built, how tall buildings can be, setbacks from property lines, parking rules, and allowed uses.",
    "Rezoning / Zoning Amendment": "Changing the official zoning classification of a specific parcel or area (for example, from residential to commercial or multi-family), which alters allowed land uses and neighboring property dynamics.",
    "Variance": "Official permission to deviate slightly from a specific zoning rule (such as a building setback or lot-size rule) due to unique property hardship, without changing the underlying zoning map.",
    "Ordinance": "A binding local law passed by a municipal governing body (like the Board of Mayor & Aldermen) that carries legal force and penalties, typically requiring multiple readings.",
    "Resolution": "A formal statement of policy, approval, authorization, or opinion by a council or school board—often used for contracts, budgets, appointments, or specific administrative actions rather than creating a standing code rule.",
    "Sole-Source / No-Bid Contract": "Awarding a contract to a single vendor without competitive bidding, allowed only under narrow statutory exceptions (such as a single qualified supplier or genuine emergency). Worth watching closely for cost and fairness.",
    "Contract Splitting": "Breaking what is effectively one larger purchase or project into multiple smaller payments or purchase orders below a competitive-bidding dollar threshold. Flagged in the radar table when cumulative payments cross your threshold.",
    "General Fund": "The main operating pot of unrestricted local tax and fee revenue used for everyday public services like police, fire, streets, administration, and local school operations.",
    "Enterprise Fund": "A self-supporting municipal account funded by user fees (such as water, sewer, or utilities) rather than general property taxes, meant to cover its own operating and capital costs.",
    "Capital Outlay / Capital Project": "Spending on long-term physical assets or major improvements—such as buildings, roofs, buses, heavy equipment, or infrastructure—rather than day-to-day supplies or salaries.",
    "Bond / Debt Service": "Borrowed money raised by issuing municipal bonds (often for major facilities or infrastructure), repaid over years with interest ('debt service') from taxes or dedicated revenues.",
    "Budget Amendment": "An official change to an already-adopted annual budget that moves money between departments/line items or adds/reduces expected revenues and appropriations mid-year.",
    "Executive Session": "A closed-door meeting or portion of a meeting permitted by state law for specific subjects—such as pending/threatened litigation, certain real estate negotiations, or personnel matters—where votes on public policy generally must occur in open session.",
    "Consent Agenda": "A group of routine items (such as approving prior minutes or routine reports) voted on together with a single motion unless a board member pulls an item out for separate discussion and vote.",
    "TPRA (Tennessee Public Records Act)": "Tennessee's open-records law (T.C.A. § 10-7-503 et seq.), giving Tennessee citizens the right to inspect and receive copies of non-exempt government records, with a 7-business-day statutory response benchmark.",
}

NON_MEMBER_KEYWORDS = (
    "guest", "special guest", "visitor", "public comment", "citizen", "resident",
    "presenter", "presentation", "consultant", "vendor", "contractor",
    "staff", "employee", "director", "chief", "attorney", "counsel", "lawyer",
    "clerk", "recorder", "finance", "superintendent", "principal", "student",
    "audience", "speaker", "deputation", "observer", "media", "press",
)

class VoteRecord(BaseModel):
    official_name: str
    motion_summary: str
    vote: str = Field(description="Yea, Nay, Abstain, or Absent")
    page_number: int = Field(default=1, description="1-based PDF page number where this vote appears (1 if HTML/text)")
    exact_quote: str = Field(default="", description="Short 6-12 word verbatim quote from the text to locate the vote")

class AttendanceRecord(BaseModel):
    official_name: str
    status: str = Field(default="Present", description="Present or Absent")
    page_number: int = Field(default=1, description="1-based PDF page number where attendance is noted (1 if HTML/text)")
    exact_quote: str = Field(default="", description="Short 6-12 word verbatim quote from the text")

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
    fiscal_year: str = Field(default="", description="Fiscal year label like 'FY2027' or 'FY2026' (July 1 - June 30 fiscal year)")
    body_name: str = Field(description="e.g., Board of Mayor and Aldermen, Fayetteville City Schools Board of Education")
    adopted_budget_usd: float = Field(
        default=0.0,
        description="Total adopted budget, annual budget, or total appropriations figure explicitly stated in the document (0.0 if none stated)",
    )
    budget_context: str = Field(
        default="",
        description="Brief note on what budget figure was stated (e.g., 'FY27 General Fund adopted budget' or 'Total school budget')",
    )
    executive_summary: str
    key_alerts: list[WatchdogAlert] = Field(
        description="Red flags: no-bid/sole-source contracts, fee/tax hikes, zoning variances, budget amendments, debt, executive sessions"
    )
    spending_items: list[SpendingItem]
    votes: list[VoteRecord]
    attendance: list[AttendanceRecord] = Field(
        default_factory=list,
        description="ONLY elected/appointed governing board members or aldermen present or absent (exclude special guests, staff, presenters, and public commenters)",
    )

# ==========================================
# 2. Fiscal Year Helpers, Cached DB & Migrations
# ==========================================
DB_PATH = "civic_watchdog.db"
UPLOAD_DIR = Path("saved_packets")
UPLOAD_DIR.mkdir(exist_ok=True)

def _fy_from_year_and_month(year_4digit: int, month_1_to_12: int | None) -> str:
    if not (2000 <= year_4digit <= 2099):
        year_4digit = datetime.now().year
    if month_1_to_12 is not None and 7 <= month_1_to_12 <= 12:
        return f"FY{year_4digit + 1}"
    return f"FY{year_4digit}"

def current_default_fy() -> str:
    now = datetime.now()
    return _fy_from_year_and_month(now.year, now.month)

def _parse_single_fy_text(text: str) -> str | None:
    if not text:
        return None
    s = str(text).strip()
    if not s:
        return None

    fy_match = re.search(r"\bFY\s*[-:]?\s*(20\d{2}|\d{2})\b", s, flags=re.IGNORECASE)
    if fy_match:
        raw_y = fy_match.group(1)
        yr_num = int(raw_y) if len(raw_y) == 4 else 2000 + int(raw_y)
        if 2000 <= yr_num <= 2099:
            return f"FY{yr_num}"

    rng_match = re.search(r"\b(20\d{2})\s*[-/]\s*(20\d{2}|\d{2})\b", s)
    if rng_match:
        end_raw = rng_match.group(2)
        end_yr = int(end_raw) if len(end_raw) == 4 else 2000 + int(end_raw)
        if 2000 <= end_yr <= 2099:
            return f"FY{end_yr}"

    iso_match = re.search(r"\b(20\d{2})[-/](0?[1-9]|1[0-2])[-/](0?[1-9]|[12]\d|3[01])\b", s)
    if iso_match:
        return _fy_from_year_and_month(int(iso_match.group(1)), int(iso_match.group(2)))

    us_match = re.search(r"\b(0?[1-9]|1[0-2])[-/](0?[1-9]|[12]\d|3[01])[-/](20\d{2})\b", s)
    if us_match:
        return _fy_from_year_and_month(int(us_match.group(3)), int(us_match.group(1)))

    mo_word_match = re.search(
        r"\b(january|jan|february|feb|march|mar|april|apr|may|june|jun|july|jul|august|aug|september|sep|sept|october|oct|november|nov|december|dec)\b[^\d]{0,15}\b(20\d{2})\b",
        s,
        flags=re.IGNORECASE,
    )
    if mo_word_match:
        mo_num = MONTH_NAME_TO_NUM.get(mo_word_match.group(1).lower())
        return _fy_from_year_and_month(int(mo_word_match.group(2)), mo_num)

    yr_only = re.search(r"\b(20\d{2})\b", s)
    if yr_only:
        return _fy_from_year_and_month(int(yr_only.group(1)), None)

    return None

def extract_fiscal_year_from_text(*texts: str) -> str:
    """Maps explicit FY tags, FY ranges, or real dates (July 1 - June 30 FY) to 'FYYYYY'."""
    for txt in texts:
        parsed = _parse_single_fy_text(txt)
        if parsed:
            return parsed
    return current_default_fy()

def normalize_fy_label(raw_fy: str, *fallbacks: str) -> str:
    cleaned = (raw_fy or "").strip()
    if cleaned:
        fy_m = re.fullmatch(r"FY\s*[-:]?\s*(20\d{2}|\d{2})", cleaned, flags=re.IGNORECASE)
        if fy_m:
            r_y = fy_m.group(1)
            y_num = int(r_y) if len(r_y) == 4 else 2000 + int(r_y)
            if 2000 <= y_num <= 2099:
                return f"FY{y_num}"
    return extract_fiscal_year_from_text(cleaned, *fallbacks)

def resolve_meeting_fiscal_year(analysis: MeetingAnalysis, source_title: str = "", source_url: str = "") -> str:
    return normalize_fy_label(analysis.fiscal_year, analysis.meeting_date, source_title, source_url)

def classify_meeting_doc_type(meeting_row) -> str:
    title = (meeting_row["source_title"] or "").lower()
    url = (meeting_row["source_url"] or "").lower()
    summary = (meeting_row["executive_summary"] or "").lower()
    combined = f"{title} {url}"

    if "agenda" in combined and "minute" not in combined:
        return "Agenda"
    if "minute" in combined:
        return "Minutes"
    if "agenda" in title:
        return "Agenda"
    if "minute" in title:
        return "Minutes"
    if "upcoming agenda" in summary or "proposed agenda" in summary:
        return "Agenda"
    return "Minutes"

def canonical_member_key(name: str) -> str:
    s = " ".join((name or "").strip().split()).lower()
    s = re.sub(r"\b(mayor|vice mayor|alderman|aldermen|ald\.?|board member|member|mr\.?|mrs\.?|ms\.?|dr\.?)\b", "", s)
    s = re.sub(r"[^a-z0-9\s]", "", s)
    return " ".join(s.split())

def looks_like_guest_or_non_member(name: str) -> bool:
    low = " ".join((name or "").strip().split()).lower()
    if not low:
        return True
    return any(kw in low for kw in NON_MEMBER_KEYWORDS)

def resolve_canonical_official_name(conn, raw_name: str, body_key: str = "") -> str:
    clean = " ".join((raw_name or "").strip().split())
    if not clean:
        return ""
    ck = canonical_member_key(clean)
    if not ck:
        return clean

    if body_key in ("bma", "school"):
        r_rows = conn.execute(
            "SELECT official_name FROM official_roster WHERE body_key = ? AND active = 1",
            (body_key,),
        ).fetchall()
    else:
        r_rows = conn.execute("SELECT official_name FROM official_roster WHERE active = 1").fetchall()

    for r in r_rows:
        r_clean = " ".join((r["official_name"] or "").strip().split())
        if canonical_member_key(r_clean) == ck:
            return r_clean

    for sql in (
        "SELECT official_name FROM official_terms WHERE official_name != ''",
        "SELECT official_name FROM attendance WHERE official_name != ''",
    ):
        for r in conn.execute(sql).fetchall():
            existing_clean = " ".join((r["official_name"] or "").strip().split())
            if canonical_member_key(existing_clean) == ck:
                return existing_clean

    return clean

def _infer_body_key_from_name_or_url(body_name: str = "", source_url: str = "") -> str:
    low = f"{(body_name or '').lower()} {(source_url or '').lower()}"
    if any(k in low for k in ("mayor", "alderman", "aldermen", "bma", "council", "fayettevilletn.com")):
        return "bma"
    if any(k in low for k in ("school", "education", "fcs", "fcsboe.org")):
        return "school"
    return ""

def _ensure_columns(cur, table_name: str, new_cols: dict[str, str]):
    existing = {row["name"] for row in cur.execute(f"PRAGMA table_info({table_name})").fetchall()}
    for col, col_def in new_cols.items():
        if col not in existing:
            cur.execute(f"ALTER TABLE {table_name} ADD COLUMN {col} {col_def}")

@st.cache_resource
def ensure_db_ready() -> str:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    cur = conn.cursor()
    cur.executescript("""
        CREATE TABLE IF NOT EXISTS settings (
            key TEXT PRIMARY KEY,
            value TEXT
        );
        CREATE TABLE IF NOT EXISTS meetings (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            meeting_date TEXT,
            fiscal_year TEXT DEFAULT '',
            body_name TEXT,
            source_title TEXT,
            source_url TEXT DEFAULT '',
            local_pdf_path TEXT DEFAULT '',
            content_hash TEXT DEFAULT '',
            adopted_budget_usd REAL DEFAULT 0.0,
            budget_context TEXT DEFAULT '',
            executive_summary TEXT,
            alerts_json TEXT,
            created_at TEXT
        );
        CREATE TABLE IF NOT EXISTS votes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            meeting_id INTEGER,
            meeting_date TEXT,
            fiscal_year TEXT DEFAULT '',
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
            fiscal_year TEXT DEFAULT '',
            body_name TEXT,
            vendor TEXT,
            amount_usd REAL,
            purpose TEXT,
            funding_source TEXT,
            page_number INTEGER DEFAULT 1,
            exact_quote TEXT DEFAULT ''
        );
        CREATE TABLE IF NOT EXISTS attendance (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            meeting_id INTEGER,
            meeting_date TEXT,
            fiscal_year TEXT DEFAULT '',
            body_name TEXT,
            official_name TEXT,
            status TEXT DEFAULT 'Present',
            UNIQUE(meeting_id, official_name)
        );
        CREATE TABLE IF NOT EXISTS official_terms (
            official_name TEXT PRIMARY KEY,
            body_key TEXT DEFAULT '',
            term_start_date TEXT DEFAULT ''
        );
        CREATE TABLE IF NOT EXISTS official_roster (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            body_key TEXT,
            official_name TEXT,
            term_start_date TEXT DEFAULT '',
            active INTEGER DEFAULT 1,
            UNIQUE(body_key, official_name)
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
    _ensure_columns(
        cur,
        "meetings",
        {
            "fiscal_year": "TEXT DEFAULT ''",
            "source_url": "TEXT DEFAULT ''",
            "local_pdf_path": "TEXT DEFAULT ''",
            "content_hash": "TEXT DEFAULT ''",
            "adopted_budget_usd": "REAL DEFAULT 0.0",
            "budget_context": "TEXT DEFAULT ''",
        },
    )
    _ensure_columns(
        cur,
        "votes",
        {
            "fiscal_year": "TEXT DEFAULT ''",
            "page_number": "INTEGER DEFAULT 1",
            "exact_quote": "TEXT DEFAULT ''",
        },
    )
    _ensure_columns(
        cur,
        "spending",
        {
            "fiscal_year": "TEXT DEFAULT ''",
            "page_number": "INTEGER DEFAULT 1",
            "exact_quote": "TEXT DEFAULT ''",
        },
    )

    for m_row in cur.execute("SELECT id, meeting_date, source_title, source_url FROM meetings WHERE COALESCE(fiscal_year, '') = ''").fetchall():
        fy_label = normalize_fy_label("", m_row["meeting_date"], m_row["source_title"], m_row["source_url"])
        cur.execute("UPDATE meetings SET fiscal_year = ? WHERE id = ?", (fy_label, m_row["id"]))
        cur.execute("UPDATE votes SET fiscal_year = ? WHERE meeting_id = ? AND COALESCE(fiscal_year, '') = ''", (fy_label, m_row["id"]))
        cur.execute("UPDATE spending SET fiscal_year = ? WHERE meeting_id = ? AND COALESCE(fiscal_year, '') = ''", (fy_label, m_row["id"]))

    for s_row in cur.execute("SELECT id, meeting_id, meeting_date FROM spending WHERE COALESCE(fiscal_year, '') = ''").fetchall():
        parent_fy = ""
        if s_row["meeting_id"] is not None:
            p_row = cur.execute("SELECT fiscal_year FROM meetings WHERE id = ?", (s_row["meeting_id"],)).fetchone()
            if p_row and (p_row["fiscal_year"] or "").strip():
                parent_fy = p_row["fiscal_year"].strip()
        s_fy = normalize_fy_label(parent_fy, s_row["meeting_date"])
        cur.execute("UPDATE spending SET fiscal_year = ? WHERE id = ?", (s_fy, s_row["id"]))

    for v_row in cur.execute("SELECT id, meeting_id, meeting_date FROM votes WHERE COALESCE(fiscal_year, '') = ''").fetchall():
        parent_fy = ""
        if v_row["meeting_id"] is not None:
            p_row = cur.execute("SELECT fiscal_year FROM meetings WHERE id = ?", (v_row["meeting_id"],)).fetchone()
            if p_row and (p_row["fiscal_year"] or "").strip():
                parent_fy = p_row["fiscal_year"].strip()
        v_fy = normalize_fy_label(parent_fy, v_row["meeting_date"])
        cur.execute("UPDATE votes SET fiscal_year = ? WHERE id = ?", (v_fy, v_row["id"]))

    for v_row in cur.execute(
        """
        SELECT v.meeting_id, v.meeting_date, COALESCE(NULLIF(v.fiscal_year, ''), NULLIF(m.fiscal_year, '')) AS fy_val,
               COALESCE(NULLIF(v.body_name, ''), COALESCE(m.body_name, '')) AS b_name,
               v.official_name, v.vote
        FROM votes v
        LEFT JOIN meetings m ON v.meeting_id = m.id
        WHERE v.meeting_id IS NOT NULL AND TRIM(COALESCE(v.official_name, '')) != ''
        """
    ).fetchall():
        if not looks_like_guest_or_non_member(v_row["official_name"]):
            st_val = "Absent" if (v_row["vote"] or "").strip().lower() == "absent" else "Present"
            fy_clean = normalize_fy_label(v_row["fy_val"], v_row["meeting_date"])
            cur.execute(
                """
                INSERT OR IGNORE INTO attendance (meeting_id, meeting_date, fiscal_year, body_name, official_name, status)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (v_row["meeting_id"], v_row["meeting_date"], fy_clean, v_row["b_name"], v_row["official_name"].strip(), st_val),
            )

    conn.commit()
    conn.close()
    return DB_PATH

def get_db():
    ensure_db_ready()
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.row_factory = sqlite3.Row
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

def get_reported_budget(ordered_meetings) -> tuple[float, str, str]:
    """Returns (budget_usd, context_note, source_label) for the active fiscal year."""
    for m in ordered_meetings:
        amt = float(m["adopted_budget_usd"] or 0.0)
        if amt > 0:
            ctx = (m["budget_context"] or "").strip()
            src = f"{m['body_name']} ({m['meeting_date']})"
            return amt, ctx, src

    return 0.0, "", ""

def resolve_host_pin() -> str:
    try:
        secret_pin = str(st.secrets.get("APP_ACCESS_PIN", "")).strip()
        if secret_pin:
            return secret_pin
    except Exception:
        pass
    return (os.environ.get("APP_ACCESS_PIN") or "").strip()

def is_host_unlocked() -> bool:
    required_pin = resolve_host_pin()
    entered_pin = (st.session_state.get("host_secret_pin") or "").strip()
    return bool(required_pin) and entered_pin == required_pin

def get_server_gemini_key() -> str:
    env_key = (os.environ.get("GEMINI_API_KEY") or "").strip()
    if env_key:
        return env_key
    try:
        return str(st.secrets.get("GEMINI_API_KEY", "")).strip()
    except Exception:
        return ""

def resolve_host_api_key(conn) -> str:
    if not is_host_unlocked():
        return ""
    user_key = (get_setting(conn, "api_key", "") or "").strip()
    if user_key:
        return user_key
    return get_server_gemini_key()

# ==========================================
# 3. Body, Fiscal Year & Attendance Helpers
# ==========================================
def body_sql_filter(body_key: str, s_alias: str = "s", m_alias: str = "m") -> tuple[str, list]:
    col_body = f"LOWER(COALESCE(NULLIF({s_alias}.body_name, ''), COALESCE({m_alias}.body_name, '')))"
    col_title = f"LOWER(COALESCE({m_alias}.source_title, ''))"
    col_url = f"LOWER(COALESCE({m_alias}.source_url, ''))"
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

def meeting_body_sql_filter(body_key: str, alias: str = "m") -> tuple[str, list]:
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

def fy_sql_filter(selected_fy: str, alias: str = "m") -> tuple[str, list]:
    fy = (selected_fy or "").strip() or current_default_fy()
    col_fy = f"COALESCE({alias}.fiscal_year, '')"
    return f"({col_fy} = ?)", [fy]

def spending_fy_sql_filter(selected_fy: str, s_alias: str = "s", m_alias: str = "m") -> tuple[str, list]:
    fy = (selected_fy or "").strip() or current_default_fy()
    col_fy = f"COALESCE(NULLIF({s_alias}.fiscal_year, ''), NULLIF({m_alias}.fiscal_year, ''), '')"
    return f"({col_fy} = ?)", [fy]

def get_all_available_fys(conn) -> list[str]:
    m_rows = conn.execute("SELECT meeting_date, fiscal_year, source_title FROM meetings").fetchall()
    s_rows = conn.execute(
        """
        SELECT s.meeting_date, COALESCE(NULLIF(s.fiscal_year, ''), NULLIF(m.fiscal_year, '')) AS fy_val
        FROM spending s
        LEFT JOIN meetings m ON s.meeting_id = m.id
        """
    ).fetchall()
    fys = {
        normalize_fy_label(r["fiscal_year"], r["meeting_date"], r["source_title"])
        for r in m_rows
    } | {
        normalize_fy_label(r["fy_val"], r["meeting_date"])
        for r in s_rows
        if (r["fy_val"] or "").strip() or (r["meeting_date"] or "").strip()
    }
    ordered = sorted([y for y in fys if y], reverse=True)
    return ordered if ordered else [current_default_fy()]

def load_body_spending_df(conn, body_key: str, selected_fy: str) -> pd.DataFrame:
    b_clause, b_params = body_sql_filter(body_key, s_alias="s", m_alias="m")
    fy_clause, fy_params = spending_fy_sql_filter(selected_fy, s_alias="s", m_alias="m")
    query = f"""
        SELECT
            s.meeting_date AS Date,
            COALESCE(NULLIF(s.fiscal_year, ''), NULLIF(m.fiscal_year, ''), '') AS Fiscal_Year,
            COALESCE(NULLIF(s.body_name, ''), COALESCE(m.body_name, '')) AS Body,
            s.vendor AS Vendor,
            s.amount_usd AS Amount,
            s.purpose AS Purpose,
            s.funding_source AS Fund,
            COALESCE(s.page_number, 1) AS Page,
            COALESCE(s.exact_quote, '') AS Quote,
            COALESCE(m.source_url, '') AS source_url
        FROM spending s
        LEFT JOIN meetings m ON s.meeting_id = m.id
        WHERE s.amount_usd > 0 AND ({b_clause}) AND ({fy_clause})
        ORDER BY s.amount_usd DESC
    """
    return pd.read_sql_query(query, conn, params=list(b_params) + list(fy_params))

def count_potential_splits(df_spending: pd.DataFrame, bid_threshold: int) -> int:
    if df_spending.empty:
        return 0
    work = df_spending.copy()
    work["norm_vendor"] = work["Vendor"].astype(str).str.strip().str.upper()
    flags = 0
    for _, grp in work.groupby("norm_vendor"):
        if len(grp) >= 2 and float(grp["Amount"].max()) < bid_threshold and float(grp["Amount"].sum()) >= bid_threshold:
            flags += 1
    return flags

def count_briefings_by_type_and_body(conn, selected_fy: str) -> dict:
    fy_clause, fy_params = fy_sql_filter(selected_fy, alias="m")
    rows = conn.execute(
        f"""
        SELECT m.id, m.meeting_date, m.fiscal_year, m.body_name, m.source_title, m.source_url, m.executive_summary
        FROM meetings m
        WHERE {fy_clause}
        """,
        fy_params,
    ).fetchall()

    counts = {
        "total": len(rows),
        "minutes": 0,
        "agendas": 0,
        "bma_minutes": 0,
        "bma_agendas": 0,
        "school_minutes": 0,
        "school_agendas": 0,
    }

    for r in rows:
        doc_type = classify_meeting_doc_type(r)
        body_l = " ".join([
            (r["body_name"] or "").lower(),
            (r["source_title"] or "").lower(),
            (r["source_url"] or "").lower(),
        ])
        is_bma = any(k in body_l for k in ("mayor", "alderman", "aldermen", "bma", "council", "fayettevilletn.com"))
        is_school = any(k in body_l for k in ("school", "education", "fcs", "fcsboe.org"))

        if doc_type == "Minutes":
            counts["minutes"] += 1
            if is_bma:
                counts["bma_minutes"] += 1
            if is_school:
                counts["school_minutes"] += 1
        else:
            counts["agendas"] += 1
            if is_bma:
                counts["bma_agendas"] += 1
            if is_school:
                counts["school_agendas"] += 1

    return counts

def get_body_roster_map(conn, body_key: str) -> dict[str, dict]:
    """Returns canonical_key -> {'name': display_name, 'term_start': term_start_date} for active members."""
    if body_key not in ("bma", "school"):
        return {}
    rows = conn.execute(
        "SELECT official_name, term_start_date FROM official_roster WHERE body_key = ? AND active = 1 ORDER BY official_name",
        (body_key,),
    ).fetchall()
    roster: dict[str, dict] = {}
    for r in rows:
        disp = " ".join((r["official_name"] or "").strip().split())
        ckey = canonical_member_key(disp)
        if ckey:
            roster[ckey] = {
                "name": disp,
                "term_start": (r["term_start_date"] or "").strip(),
            }
    return roster

def compute_attendance_summary_df(conn, body_key: str, selected_fy: str) -> tuple[pd.DataFrame, int]:
    """Calculates board/alderman attendance % excluding special guests and honoring post-election term starts."""
    m_b_clause, m_b_params = meeting_body_sql_filter(body_key, alias="m")
    fy_clause, fy_params = fy_sql_filter(selected_fy, alias="m")

    meetings_rows = conn.execute(
        f"SELECT m.id, m.meeting_date FROM meetings m WHERE ({m_b_clause}) AND ({fy_clause})",
        list(m_b_params) + list(fy_params),
    ).fetchall()

    fy_meeting_dates: list[str] = sorted({
        (r["meeting_date"] or "").strip()
        for r in meetings_rows
        if (r["meeting_date"] or "").strip()
    })
    total_meetings = max(
        len(fy_meeting_dates),
        len({(r["meeting_date"] or "").strip() or f"id:{r['id']}" for r in meetings_rows}),
    )

    att_rows = conn.execute(
        """
        SELECT a.official_name, a.status, a.meeting_date, a.meeting_id, COALESCE(a.body_name, '') AS body_name
        FROM attendance a
        LEFT JOIN meetings m ON a.meeting_id = m.id
        WHERE COALESCE(NULLIF(a.fiscal_year, ''), COALESCE(m.fiscal_year, '')) = ?
        """,
        [selected_fy],
    ).fetchall()

    m_body_map = {
        r["id"]: (
            ((r["body_name"] or "") + " " + (r["source_title"] or "") + " " + (r["source_url"] or "")).lower()
        )
        for r in conn.execute("SELECT id, body_name, source_title, source_url FROM meetings").fetchall()
    }

    def _matches_body(row) -> bool:
        if body_key not in ("bma", "school"):
            return True
        b_txt = (row["body_name"] or "").lower() if "body_name" in row.keys() else ""
        if row["meeting_id"] in m_body_map:
            b_txt = f"{b_txt} {m_body_map[row['meeting_id']]}"
        if body_key == "bma":
            return any(k in b_txt for k in ("mayor", "alderman", "aldermen", "bma", "council", "fayettevilletn.com"))
        return any(k in b_txt for k in ("school", "education", "fcs", "fcsboe.org"))

    roster_map = get_body_roster_map(conn, body_key)
    has_roster = len(roster_map) > 0

    filtered_att = []
    for r in att_rows:
        raw_nm = (r["official_name"] or "").strip()
        if not raw_nm or not _matches_body(r):
            continue
        ckey = canonical_member_key(raw_nm)
        if has_roster:
            if ckey not in roster_map:
                continue
        else:
            if looks_like_guest_or_non_member(raw_nm):
                continue
        filtered_att.append(r)

    if total_meetings == 0 and filtered_att:
        total_meetings = len({
            (r["meeting_date"] or "").strip() or f"id:{r['meeting_id']}"
            for r in filtered_att
        })

    if total_meetings == 0 or (not filtered_att and not has_roster):
        return (
            pd.DataFrame(columns=["Member", "Term Status", "Attended", "Absent", "Eligible Mtgs", "Attendance %"]),
            total_meetings,
        )

    term_overrides: dict[str, str] = {}
    for r in conn.execute("SELECT official_name, term_start_date FROM official_terms").fetchall():
        ck = canonical_member_key(r["official_name"] or "")
        if ck and (r["term_start_date"] or "").strip():
            term_overrides[ck] = (r["term_start_date"] or "").strip()

    for ck, r_info in roster_map.items():
        if r_info.get("term_start"):
            term_overrides[ck] = r_info["term_start"]

    earliest_seen: dict[str, str] = {}
    for r in conn.execute(
        """
        SELECT official_name, MIN(meeting_date) AS first_dt
        FROM attendance
        WHERE TRIM(COALESCE(official_name, '')) != '' AND TRIM(COALESCE(meeting_date, '')) != ''
        GROUP BY LOWER(TRIM(official_name))
        """
    ).fetchall():
        ck = canonical_member_key(r["official_name"] or "")
        if ck and r["first_dt"]:
            prev = earliest_seen.get(ck)
            if not prev or r["first_dt"].strip() < prev:
                earliest_seen[ck] = r["first_dt"].strip()

    official_stats: dict[str, dict] = {}
    for ck, r_info in roster_map.items():
        official_stats[ck] = {
            "Member": r_info["name"],
            "present_meetings": set(),
            "absent_meetings": set(),
        }

    for r in filtered_att:
        clean_name = " ".join((r["official_name"] or "").strip().split())
        ck = canonical_member_key(clean_name)
        if not ck:
            continue
        display_nm = roster_map[ck]["name"] if ck in roster_map else clean_name
        m_key = (r["meeting_date"] or "").strip() or f"id:{r['meeting_id']}"
        is_absent = (r["status"] or "").strip().lower() == "absent"

        if ck not in official_stats:
            official_stats[ck] = {
                "Member": display_nm,
                "present_meetings": set(),
                "absent_meetings": set(),
            }

        if is_absent:
            official_stats[ck]["absent_meetings"].add(m_key)
        else:
            official_stats[ck]["present_meetings"].add(m_key)

    if not official_stats:
        return (
            pd.DataFrame(columns=["Member", "Term Status", "Attended", "Absent", "Eligible Mtgs", "Attendance %"]),
            total_meetings,
        )

    earliest_body_fy_date = fy_meeting_dates[0] if fy_meeting_dates else ""

    rows_out = []
    for ck, st_entry in official_stats.items():
        start_dt = term_overrides.get(ck) or earliest_seen.get(ck, "")
        present_cnt = len(st_entry["present_meetings"])
        absent_only = st_entry["absent_meetings"] - st_entry["present_meetings"]
        absent_cnt = len(absent_only)

        if start_dt and fy_meeting_dates:
            eligible_dates = [d for d in fy_meeting_dates if d >= start_dt]
            eligible_cnt = max(len(eligible_dates), present_cnt + absent_cnt, 1 if (present_cnt + absent_cnt) > 0 else 0)
        else:
            eligible_cnt = max(total_meetings, present_cnt + absent_cnt, 1 if (present_cnt + absent_cnt) > 0 else 0)

        is_new_member = bool(
            start_dt
            and earliest_body_fy_date
            and start_dt > earliest_body_fy_date
            and total_meetings > 0
            and eligible_cnt < total_meetings
        )
        term_badge = f"New Term (since {start_dt})" if is_new_member else "Full FY"

        pct = round((present_cnt / eligible_cnt) * 100.0, 1) if eligible_cnt > 0 else 0.0
        rows_out.append({
            "Member": st_entry["Member"],
            "Term Status": term_badge,
            "Attended": present_cnt,
            "Absent": absent_cnt,
            "Eligible Mtgs": eligible_cnt,
            "Attendance %": pct,
        })

    df_out = pd.DataFrame(rows_out).sort_values(
        by=["Attendance %", "Attended", "Member"],
        ascending=[False, False, True],
    )
    return df_out, total_meetings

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
    cur.execute("DELETE FROM attendance WHERE meeting_id = ?", (meeting_id,))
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

# ==========================================
# 6. Gemini Client & Watchdog AI Functions
# ==========================================
MODEL_ID = "gemini-3.5-flash-lite"

def run_gemini_text(api_key: str, contents, config: types.GenerateContentConfig | None = None):
    clean_key = (api_key or "").strip()
    if not clean_key:
        raise ValueError("Host AI access is locked or missing a Gemini API key.")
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
    {hint_line}Analyze this agenda or minutes document using a July 1 - June 30 fiscal year (so July-December dates belong to the following fiscal year, e.g., July-December 2026 is FY2027; January-June 2026 is FY2026).
    1. Summarize what matters to local residents, parents, and taxpayers in plain English. When you use a municipal/budget/zoning term (such as grant, zoning, variance, ordinance, resolution, sole-source, enterprise fund, bond, or executive session), briefly clarify what it means in plain language.
    2. Include meeting_date (YYYY-MM-DD if available) and fiscal_year (e.g. 'FY2027' or 'FY2026').
    3. If the document states a total adopted budget, annual budget, or total appropriations figure for the body, set adopted_budget_usd to that dollar figure and summarize what it covers in budget_context (otherwise set adopted_budget_usd to 0.0).
    4. Flag any no-bid/sole-source contracts, budget amendments, tax/rate increases, rezoning, debt issuance, grant conditions, or executive sessions.
    5. Extract every dollar appropriation, disbursement total, grant, contract, or expenditure item.
    6. Extract every roll-call or recorded vote by official name (including motion maker/seconder votes when recorded). If this is an upcoming agenda with no votes yet, return an empty list for votes.
    7. Extract attendance (official_name and status 'Present' or 'Absent') ONLY for elected or appointed aldermen or school board members—NEVER include special guests, presenters, staff, department heads, attorneys, clerks, or public commenters.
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
    fy_label = resolve_meeting_fiscal_year(analysis, source_title=source_title, source_url=source_url)
    b_key = _infer_body_key_from_name_or_url(analysis.body_name, source_url)
    cur = conn.cursor()
    alerts_payload = [a.model_dump() for a in analysis.key_alerts]
    now_iso = datetime.now().isoformat()

    existing = find_existing_meeting(conn, content_hash=content_hash, source_url=source_url)
    if existing:
        meeting_id = existing["id"]
        cur.execute(
            """UPDATE meetings
               SET meeting_date = ?, fiscal_year = ?, body_name = ?, source_title = ?,
                   source_url = COALESCE(NULLIF(?, ''), source_url),
                   local_pdf_path = COALESCE(NULLIF(?, ''), local_pdf_path),
                   content_hash = COALESCE(NULLIF(?, ''), content_hash),
                   adopted_budget_usd = ?, budget_context = ?, executive_summary = ?,
                   alerts_json = ?, created_at = ?
               WHERE id = ?""",
            (
                analysis.meeting_date,
                fy_label,
                analysis.body_name,
                source_title,
                source_url,
                local_pdf_path,
                content_hash,
                float(analysis.adopted_budget_usd or 0.0),
                (analysis.budget_context or "").strip(),
                analysis.executive_summary,
                json.dumps(alerts_payload),
                now_iso,
                meeting_id,
            ),
        )
        cur.execute("DELETE FROM votes WHERE meeting_id = ?", (meeting_id,))
        cur.execute("DELETE FROM spending WHERE meeting_id = ?", (meeting_id,))
        cur.execute("DELETE FROM attendance WHERE meeting_id = ?", (meeting_id,))
    else:
        cur.execute(
            """INSERT INTO meetings
               (meeting_date, fiscal_year, body_name, source_title, source_url, local_pdf_path, content_hash, adopted_budget_usd, budget_context, executive_summary, alerts_json, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                analysis.meeting_date,
                fy_label,
                analysis.body_name,
                source_title,
                source_url,
                local_pdf_path,
                content_hash,
                float(analysis.adopted_budget_usd or 0.0),
                (analysis.budget_context or "").strip(),
                analysis.executive_summary,
                json.dumps(alerts_payload),
                now_iso,
            ),
        )
        meeting_id = cur.lastrowid

    for v in analysis.votes:
        norm_official = resolve_canonical_official_name(conn, v.official_name, body_key=b_key)
        cur.execute(
            """INSERT INTO votes (meeting_id, meeting_date, fiscal_year, body_name, official_name, motion_summary, vote, page_number, exact_quote)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                meeting_id,
                analysis.meeting_date,
                fy_label,
                analysis.body_name,
                norm_official or v.official_name,
                v.motion_summary,
                v.vote,
                v.page_number,
                v.exact_quote,
            ),
        )
        if norm_official and not looks_like_guest_or_non_member(norm_official):
            st_inferred = "Absent" if (v.vote or "").strip().lower() == "absent" else "Present"
            cur.execute(
                """INSERT OR REPLACE INTO attendance (meeting_id, meeting_date, fiscal_year, body_name, official_name, status)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (meeting_id, analysis.meeting_date, fy_label, analysis.body_name, norm_official, st_inferred),
            )

    for att in analysis.attendance:
        norm_official = resolve_canonical_official_name(conn, att.official_name, body_key=b_key)
        if norm_official and not looks_like_guest_or_non_member(norm_official):
            st_val = "Absent" if (att.status or "").strip().lower() == "absent" else "Present"
            cur.execute(
                """INSERT OR REPLACE INTO attendance (meeting_id, meeting_date, fiscal_year, body_name, official_name, status)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (meeting_id, analysis.meeting_date, fy_label, analysis.body_name, norm_official, st_val),
            )

    for s in analysis.spending_items:
        cur.execute(
            """INSERT INTO spending (meeting_id, meeting_date, fiscal_year, body_name, vendor, amount_usd, purpose, funding_source, page_number, exact_quote)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                meeting_id,
                analysis.meeting_date,
                fy_label,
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
    iframe = f'<iframe src="data:application/pdf;base64,{b64}#page={max(1, int(page_number or 1))}" width="100%" height="560px" style="border: 1px solid rgba(148, 163, 184, 0.3); border-radius: 8px;"></iframe>'
    st.markdown(iframe, unsafe_allow_html=True)

def send_smtp_email(conn, to_email: str, subject: str, body: str):
    smtp_host = get_setting(conn, "smtp_host", "smtp.gmail.com")
    smtp_port = int(get_setting(conn, "smtp_port", "587"))
    smtp_user = get_setting(conn, "smtp_user", "")
    smtp_pass = get_setting(conn, "smtp_pass", "")

    if not smtp_user or not smtp_pass:
        raise ValueError("SMTP credentials are not configured.")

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
# 7. Overview Tab, Workspace, Chart & Glossary UI
# ==========================================
def render_reported_budget_card(
    section_label: str,
    fy_suffix: str,
    actual_spent: float,
    reported_budget: float,
    budget_context: str,
    budget_source: str,
):
    with st.expander(f"Reported Budget vs. Actual Spending{fy_suffix}", expanded=False):
        if reported_budget > 0:
            remaining = reported_budget - actual_spent
            c1, c2, c3 = st.columns(3)
            c1.metric("Reported Budget", f"${reported_budget:,.2f}")
            c2.metric(f"Actual Spent{fy_suffix}", f"${actual_spent:,.2f}")
            if remaining >= 0:
                c3.metric("Remaining Budget", f"${remaining:,.2f}", delta="Under reported budget")
            else:
                c3.metric("Over Budget By", f"${abs(remaining):,.2f}", delta=f"-${abs(remaining):,.2f}", delta_color="inverse")

            pct_used = (actual_spent / reported_budget) * 100.0
            st.progress(min(1.0, max(0.0, actual_spent / reported_budget)))

            detail_bits = [f"**{pct_used:.1f}%** of reported budget used"]
            if remaining >= 0:
                detail_bits.append(f"**${remaining:,.2f}** remaining")
            else:
                detail_bits.append(f"**${abs(remaining):,.2f}** over reported budget")
            if budget_context:
                detail_bits.append(budget_context)
            if budget_source:
                detail_bits.append(f"Source: {budget_source}")
            st.caption(" • ".join(detail_bits))
        else:
            st.metric(f"Actual Spent{fy_suffix}", f"${actual_spent:,.2f}")
            st.caption("No budget figure has been extracted from the analyzed packets for this fiscal year yet.")

def render_attendance_section(conn, body_key: str, section_label: str, selected_fy: str, fy_suffix: str, host_unlocked: bool = False):
    df_att, total_meetings = compute_attendance_summary_df(conn, body_key, selected_fy)
    roster_map = get_body_roster_map(conn, body_key)
    roster_note = "Filtered to official board/alderman roster (special guests excluded)." if roster_map else "Special guests & non-members excluded."

    with st.expander(f"Member Attendance % ({len(df_att)} members){fy_suffix}", expanded=False):
        st.caption(
            f"Based on {total_meetings} tracked {section_label} meeting(s){fy_suffix}. "
            f"{roster_note} Post-election members are scored only on meetings on or after their term start date."
        )
        if not df_att.empty:
            st.dataframe(
                df_att,
                use_container_width=True,
                hide_index=True,
                column_config={
                    "Attendance %": st.column_config.NumberColumn("Attendance %", format="%.1f%%"),
                },
            )
        else:
            st.info(f"No board/alderman attendance records found for {section_label}{fy_suffix} yet.")

        if host_unlocked and body_key in ("bma", "school"):
            st.divider()
            st.markdown("**Official Board / Alderman Roster (Excludes Special Guests)**")
            r_col1, r_col2, r_col3 = st.columns([2.1, 1.4, 1.0])
            new_mem_name = r_col1.text_input(
                "Add / Update Official Member",
                placeholder="e.g., Alderman Jane Doe or Board Member John Smith",
                key=f"roster_name_{body_key}",
            )
            new_mem_start = r_col2.text_input(
                "Term Start (optional YYYY-MM-DD)",
                placeholder="e.g., 2026-11-10",
                key=f"roster_start_{body_key}",
            )
            if r_col3.button("Add Member", key=f"roster_add_{body_key}", use_container_width=True):
                clean_m = " ".join((new_mem_name or "").strip().split())
                t_dt = new_mem_start.strip()
                if not clean_m:
                    st.warning("Enter an official member's name.")
                elif t_dt and not re.fullmatch(r"20\d{2}-\d{2}-\d{2}", t_dt):
                    st.warning("Term start date must be YYYY-MM-DD or left blank.")
                else:
                    conn.execute(
                        """INSERT INTO official_roster (body_key, official_name, term_start_date, active)
                           VALUES (?, ?, ?, 1)
                           ON CONFLICT(body_key, official_name) DO UPDATE SET term_start_date = excluded.term_start_date, active = 1""",
                        (body_key, clean_m, t_dt),
                    )
                    if t_dt:
                        conn.execute(
                            """INSERT INTO official_terms (official_name, body_key, term_start_date)
                               VALUES (?, ?, ?)
                               ON CONFLICT(official_name) DO UPDATE SET body_key = excluded.body_key, term_start_date = excluded.term_start_date""",
                            (clean_m, body_key, t_dt),
                        )
                    conn.commit()
                    st.success(f"Added {clean_m} to {section_label} roster.")
                    st.rerun()

            if roster_map:
                roster_names = [info["name"] for info in roster_map.values()]
                rem_c1, rem_c2 = st.columns([3.5, 1.5])
                rem_pick = rem_c1.selectbox("Active Roster Members", options=roster_names, key=f"roster_rem_sel_{body_key}")
                if rem_c2.button("Remove from Roster", key=f"roster_rem_btn_{body_key}", use_container_width=True):
                    conn.execute(
                        "DELETE FROM official_roster WHERE body_key = ? AND official_name = ?",
                        (body_key, rem_pick),
                    )
                    conn.commit()
                    st.success(f"Removed {rem_pick} from roster.")
                    st.rerun()

            m_b_clause, m_b_params = meeting_body_sql_filter(body_key, alias="m")
            m_choices = conn.execute(
                f"SELECT id, meeting_date, fiscal_year, source_title FROM meetings m WHERE {m_b_clause} ORDER BY m.meeting_date DESC, m.id DESC",
                m_b_params,
            ).fetchall()
            if m_choices:
                st.divider()
                st.markdown("**Record or Update Member Attendance for a Meeting**")
                m_map = {
                    f"[{normalize_fy_label(r['fiscal_year'], r['meeting_date'], r['source_title'])}] {r['meeting_date']} — {r['source_title']}": r
                    for r in m_choices
                }
                picked_m_label = st.selectbox("Meeting", options=list(m_map.keys()), key=f"att_m_sel_{body_key}")
                picked_m = m_map[picked_m_label]

                member_options = [info["name"] for info in roster_map.values()] if roster_map else sorted({
                    " ".join((r["official_name"] or "").strip().split())
                    for r in conn.execute("SELECT official_name FROM attendance WHERE official_name != ''").fetchall()
                    if not looks_like_guest_or_non_member(r["official_name"] or "")
                })
                existing_for_m = {
                    canonical_member_key(r["official_name"] or ""): r["status"]
                    for r in conn.execute("SELECT official_name, status FROM attendance WHERE meeting_id = ?", (picked_m["id"],)).fetchall()
                }

                c_name, c_status, c_btn = st.columns([2.2, 1.3, 1.1])
                official_pick = c_name.selectbox(
                    "Board / Alderman Member",
                    options=member_options if member_options else ["-- Add member to roster above --"],
                    key=f"att_off_pick_{body_key}_{picked_m['id']}",
                )
                default_st_idx = 1 if existing_for_m.get(canonical_member_key(official_pick or ""), "Present").lower() == "absent" else 0
                status_pick = c_status.selectbox("Status", ["Present", "Absent"], index=default_st_idx, key=f"att_st_{body_key}_{picked_m['id']}")

                if c_btn.button("Save", key=f"att_save_{body_key}_{picked_m['id']}", use_container_width=True):
                    if not official_pick or official_pick.startswith("--"):
                        st.warning("Select a board or alderman member first.")
                    else:
                        m_fy = normalize_fy_label(picked_m["fiscal_year"], picked_m["meeting_date"], picked_m["source_title"])
                        conn.execute(
                            """INSERT OR REPLACE INTO attendance (meeting_id, meeting_date, fiscal_year, body_name, official_name, status)
                               VALUES (?, ?, ?, ?, ?, ?)""",
                            (picked_m["id"], picked_m["meeting_date"], m_fy, section_label, official_pick, status_pick),
                        )
                        conn.commit()
                        st.success(f"Saved {official_pick} as {status_pick}.")
                        st.rerun()

def build_spending_pie_figure(df_spending: pd.DataFrame, chart_title: str, group_choice: str = "Vendor", top_n: int = 7, as_donut: bool = True):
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
        title=chart_title,
        color_discrete_sequence=px.colors.qualitative.Safe,
    )
    fig.update_traces(
        textposition="inside",
        textinfo="percent+label",
        hovertemplate="<b>%{label}</b><br>Amount: $%{value:,.2f}<br>Share: %{percent}<extra></extra>",
    )
    fig.update_layout(
        margin=dict(t=44, b=16, l=8, r=8),
        height=350,
        paper_bgcolor="rgba(0,0,0,0)",
        plot_bgcolor="rgba(0,0,0,0)",
    )
    return fig

def build_multi_fy_spending_figure(conn, fy_options: list[str]) -> px.bar:
    chrono_fys = sorted(fy_options)
    records = []
    for fy in chrono_fys:
        df_b = load_body_spending_df(conn, "bma", fy)
        df_s = load_body_spending_df(conn, "school", fy)
        b_amt = float(df_b["Amount"].sum()) if not df_b.empty else 0.0
        s_amt = float(df_s["Amount"].sum()) if not df_s.empty else 0.0
        records.append({"Fiscal Year": fy, "Governing Body": "BMA", "Spending ($)": b_amt})
        records.append({"Fiscal Year": fy, "Governing Body": "School Board (FCS)", "Spending ($)": s_amt})

    df_multi = pd.DataFrame(records)
    fig = px.bar(
        df_multi,
        x="Fiscal Year",
        y="Spending ($)",
        color="Governing Body",
        barmode="group",
        title="Tracked Spending Across Fiscal Years (Jul 1 – Jun 30)",
        color_discrete_sequence=px.colors.qualitative.Safe,
    )
    fig.update_traces(
        hovertemplate="<b>%{x}</b> — %{fullData.name}<br>Tracked Spending: $%{y:,.2f}<extra></extra>",
    )
    fig.update_layout(
        margin=dict(t=44, b=16, l=8, r=8),
        height=340,
        paper_bgcolor="rgba(0,0,0,0)",
        plot_bgcolor="rgba(0,0,0,0)",
    )
    return fig

def render_spending_pie_chart(df_spending: pd.DataFrame, section_label: str, fy_suffix: str, key_prefix: str):
    if df_spending.empty or df_spending["Amount"].sum() <= 0:
        st.info(f"No spending items with dollar amounts to chart for {section_label}{fy_suffix}.")
        return

    with st.expander(f"Spending Breakdown Chart{fy_suffix}", expanded=False):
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

        fig = build_spending_pie_figure(
            df_spending,
            chart_title=f"{section_label}{fy_suffix} Spending by {group_choice}",
            group_choice=group_choice,
            top_n=top_n,
            as_donut=as_donut,
        )
        st.plotly_chart(fig, use_container_width=True, key=f"plotly_chart_{key_prefix}")

def render_overview_tab(conn, town: str, state: str, bid_threshold: int):
    fy_options = get_all_available_fys(conn)

    top_l, top_r = st.columns([3.5, 1.3])
    top_l.subheader(f"{town} Fiscal Overview")
    top_l.caption(f"July 1 – June 30 fiscal year • {town}, {state}")
    selected_fy = top_r.selectbox(
        "Fiscal Year",
        options=fy_options,
        index=0,
        label_visibility="collapsed",
        key="overview_fy_selector",
    )

    fy_suffix = f" ({selected_fy})"
    df_bma = load_body_spending_df(conn, "bma", selected_fy)
    df_school = load_body_spending_df(conn, "school", selected_fy)

    bma_total = float(df_bma["Amount"].sum()) if not df_bma.empty else 0.0
    school_total = float(df_school["Amount"].sum()) if not df_school.empty else 0.0
    combined_total = bma_total + school_total
    splits_total = count_potential_splits(df_bma, bid_threshold) + count_potential_splits(df_school, bid_threshold)

    k1, k2, k3, k4 = st.columns(4)
    k1.metric(f"Total FY Spending{fy_suffix}", f"${combined_total:,.0f}")
    k2.metric(f"BMA Spending{fy_suffix}", f"${bma_total:,.0f}")
    k3.metric(f"School Board (FCS){fy_suffix}", f"${school_total:,.0f}")
    k4.metric(f"Potential Splits{fy_suffix}", splits_total)

    doc_counts = count_briefings_by_type_and_body(conn, selected_fy)
    b_col1, b_col2, b_col3 = st.columns(3)
    b_col1.metric(f"Briefings{fy_suffix}", doc_counts["total"])
    b_col2.metric(
        f"Minutes{fy_suffix}",
        doc_counts["minutes"],
        delta=f"BMA {doc_counts['bma_minutes']} • FCS {doc_counts['school_minutes']}",
        delta_color="off",
    )
    b_col3.metric(
        f"Agendas{fy_suffix}",
        doc_counts["agendas"],
        delta=f"BMA {doc_counts['bma_agendas']} • FCS {doc_counts['school_agendas']}",
        delta_color="off",
    )

    with st.expander("Chart Display Options", expanded=False):
        ctrl1, ctrl2, ctrl3 = st.columns([1.6, 1.4, 1.2])
        ctrl1.selectbox(
            "Group slices by",
            ["Vendor", "Fund", "Date"],
            key=f"ov_pie_grp_{selected_fy}",
        )
        ctrl2.slider(
            "Top slices per chart",
            min_value=3,
            max_value=12,
            value=7,
            key=f"ov_pie_top_{selected_fy}",
        )
        ctrl3.checkbox(
            "Donut hole",
            value=True,
            key=f"ov_pie_donut_{selected_fy}",
        )

    home_group = st.session_state.get(f"ov_pie_grp_{selected_fy}", "Vendor")
    home_top = st.session_state.get(f"ov_pie_top_{selected_fy}", 7)
    home_donut = st.session_state.get(f"ov_pie_donut_{selected_fy}", True)

    c_left, c_right = st.columns(2)
    with c_left:
        with st.container(border=True):
            if not df_bma.empty and bma_total > 0:
                st.plotly_chart(
                    build_spending_pie_figure(
                        df_bma,
                        chart_title=f"BMA{fy_suffix} Spending by {home_group}",
                        group_choice=home_group,
                        top_n=home_top,
                        as_donut=home_donut,
                    ),
                    use_container_width=True,
                    key=f"ov_plotly_bma_{selected_fy}",
                )
            else:
                st.info(f"No BMA spending items recorded{fy_suffix}.")

    with c_right:
        with st.container(border=True):
            if not df_school.empty and school_total > 0:
                st.plotly_chart(
                    build_spending_pie_figure(
                        df_school,
                        chart_title=f"School Board (FCS){fy_suffix} Spending by {home_group}",
                        group_choice=home_group,
                        top_n=home_top,
                        as_donut=home_donut,
                    ),
                    use_container_width=True,
                    key=f"ov_plotly_school_{selected_fy}",
                )
            else:
                st.info(f"No School Board (FCS) spending items recorded{fy_suffix}.")

    if len(fy_options) >= 1:
        with st.expander("Multi-FY Spending Comparison", expanded=False):
            st.plotly_chart(
                build_multi_fy_spending_figure(conn, fy_options),
                use_container_width=True,
                key="ov_multi_fy_bar",
            )

    with st.expander(f"Aldermen & Board Attendance %{fy_suffix}", expanded=False):
        st.caption("Board members & aldermen only (special guests excluded). Post-election members are scored from their term start.")
        df_bma_att, bma_mtgs = compute_attendance_summary_df(conn, "bma", selected_fy)
        df_sch_att, sch_mtgs = compute_attendance_summary_df(conn, "school", selected_fy)
        ac1, ac2 = st.columns(2)
        with ac1:
            st.markdown(f"**Aldermen (BMA) — {bma_mtgs} meeting(s)**")
            if not df_bma_att.empty:
                st.dataframe(
                    df_bma_att,
                    use_container_width=True,
                    hide_index=True,
                    column_config={"Attendance %": st.column_config.NumberColumn("Attendance %", format="%.1f%%")},
                )
            else:
                st.info("No BMA member attendance records yet.")
        with ac2:
            st.markdown(f"**School Board (FCS) — {sch_mtgs} meeting(s)**")
            if not df_sch_att.empty:
                st.dataframe(
                    df_sch_att,
                    use_container_width=True,
                    hide_index=True,
                    column_config={"Attendance %": st.column_config.NumberColumn("Attendance %", format="%.1f%%")},
                )
            else:
                st.info("No FCS board attendance records yet.")

    combined_df = pd.concat([df_bma, df_school], ignore_index=True)
    with st.expander(f"Top Recipients & Funds Summary{fy_suffix}", expanded=False):
        if not combined_df.empty:
            top_vendors = (
                combined_df.groupby(["Vendor", "Body"], dropna=False)
                .agg(Items=("Amount", "count"), Total=("Amount", "sum"))
                .reset_index()
                .sort_values("Total", ascending=False)
                .head(10)
            )
            st.dataframe(
                top_vendors,
                use_container_width=True,
                hide_index=True,
                column_config={
                    "Total": st.column_config.NumberColumn("Total", format="$%.2f"),
                },
            )
        else:
            st.info(f"No spending records available{fy_suffix}.")

def render_inline_jargon_helper(api_key: str, town: str, state: str, key_prefix: str, allow_custom_ai: bool):
    with st.expander("Quick Term Explainer", expanded=False):
        preset = st.selectbox(
            "Common civic & budget terms",
            ["-- Select a term --"] + list(CIVIC_GLOSSARY.keys()),
            key=f"{key_prefix}_preset",
        )
        if preset != "-- Select a term --":
            st.info(f"**{preset}:** {CIVIC_GLOSSARY[preset]}")

        if allow_custom_ai and api_key:
            custom_q = st.text_input(
                "Or ask about a phrase from a packet",
                placeholder="e.g., What does 'R-2 zoning' or 'Title I carryover' mean?",
                key=f"{key_prefix}_custom_q",
            )
            ans_key = f"{key_prefix}_custom_ans"
            if st.button("Explain Term", key=f"{key_prefix}_btn"):
                if not custom_q.strip():
                    st.warning("Type a term or phrase above.")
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

def _render_single_briefing_card(
    conn,
    m,
    body_key: str,
    expand_mode: str,
    idx_m: int,
    host_unlocked: bool,
):
    vote_cnt = conn.execute("SELECT COUNT(*) AS c FROM votes WHERE meeting_id = ?", (m["id"],)).fetchone()["c"]
    spend_cnt = conn.execute("SELECT COUNT(*) AS c FROM spending WHERE meeting_id = ?", (m["id"],)).fetchone()["c"]
    att_cnt = conn.execute("SELECT COUNT(*) AS c FROM attendance WHERE meeting_id = ?", (m["id"],)).fetchone()["c"]
    alerts = json.loads(m["alerts_json"] or "[]")
    m_fy = normalize_fy_label(m["fiscal_year"], m["meeting_date"], m["source_title"])
    doc_kind = classify_meeting_doc_type(m)
    alert_badge = f" • {len(alerts)} alert(s)" if alerts else ""

    if expand_mode == "Expand All":
        is_exp = True
    elif expand_mode == "Top Only":
        is_exp = (idx_m == 0)
    else:
        is_exp = False

    with st.expander(
        f"[{m_fy}] [{doc_kind}] {m['meeting_date']} — {m['body_name']} ({m['source_title']}) • {spend_cnt} spending / {vote_cnt} votes / {att_cnt} attendance{alert_badge}",
        expanded=is_exp,
    ):
        if host_unlocked:
            top_meta, top_del = st.columns([5.2, 1.1])
            with top_meta:
                src_part = f"[{m['source_title']}]({m['source_url']})" if m["source_url"] else m["source_title"]
                st.caption(f"{m_fy} • {doc_kind} • Source: {src_part} • Analyzed {m['created_at'][:16].replace('T', ' ')}")
            with top_del:
                if st.button("Delete", key=f"ask_del_{body_key}_{m['id']}", use_container_width=True):
                    st.session_state[f"confirm_del_{m['id']}"] = True

            if st.session_state.get(f"confirm_del_{m['id']}"):
                st.error(
                    f"Permanently delete **{m['body_name']} ({m['meeting_date']})** along with **{spend_cnt} spending row(s)** and **{vote_cnt} vote record(s)**?"
                )
                dc1, dc2, _ = st.columns([1.4, 1, 3.2])
                if dc1.button("Yes, Delete", key=f"yes_del_{body_key}_{m['id']}", type="primary"):
                    delete_meeting(conn, m["id"])
                    st.session_state.pop(f"confirm_del_{m['id']}", None)
                    st.session_state.pop(f"preview_{m['id']}", None)
                    st.rerun()
                if dc2.button("Cancel", key=f"no_del_{body_key}_{m['id']}"):
                    st.session_state.pop(f"confirm_del_{m['id']}", None)
                    st.rerun()
        else:
            src_part = f"[{m['source_title']}]({m['source_url']})" if m["source_url"] else m["source_title"]
            st.caption(f"{m_fy} • {doc_kind} • Source: {src_part}")

        if float(m["adopted_budget_usd"] or 0.0) > 0:
            b_note = f" ({m['budget_context']})" if m["budget_context"] else ""
            st.info(f"**Reported Budget in Packet ({m_fy}):** ${float(m['adopted_budget_usd']):,.2f}{b_note}")

        st.write(m["executive_summary"])

        if alerts:
            st.markdown("**Watchdog Alerts**")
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

                if m["local_pdf_path"] and Path(m["local_pdf_path"]).exists():
                    if st.button(f"Page {page_num}", key=f"pdf_{body_key}_{m['id']}_{a_idx}"):
                        st.session_state[f"preview_{m['id']}"] = page_num

            preview_page = st.session_state.get(f"preview_{m['id']}")
            if preview_page and m["local_pdf_path"] and Path(m["local_pdf_path"]).exists():
                st.markdown(f"**Viewing `{m['source_title']}` — Page {preview_page}:**")
                if st.button("Close Preview", key=f"close_pdf_{body_key}_{m['id']}"):
                    del st.session_state[f"preview_{m['id']}"]
                    st.rerun()
                render_local_pdf_at_page(m["local_pdf_path"], preview_page)

def render_body_workspace(
    conn,
    api_key: str,
    town: str,
    state: str,
    body_key: str,
    section_label: str,
    bid_threshold: int,
    host_unlocked: bool,
):
    m_b_clause, m_b_params = meeting_body_sql_filter(body_key, alias="m")
    s_b_clause, s_b_params = body_sql_filter(body_key, s_alias="s", m_alias="m")

    all_body_meetings = conn.execute(
        f"SELECT m.* FROM meetings m WHERE {m_b_clause} ORDER BY m.meeting_date DESC, m.id DESC",
        m_b_params,
    ).fetchall()

    spend_fy_rows = conn.execute(
        f"""
        SELECT COALESCE(NULLIF(s.fiscal_year, ''), NULLIF(m.fiscal_year, '')) AS fy_val
        FROM spending s
        LEFT JOIN meetings m ON s.meeting_id = m.id
        WHERE {s_b_clause}
        """,
        s_b_params,
    ).fetchall()

    available_fys = sorted(
        {
            normalize_fy_label(m["fiscal_year"], m["meeting_date"], m["source_title"])
            for m in all_body_meetings
        }
        | {
            normalize_fy_label(r["fy_val"])
            for r in spend_fy_rows
            if (r["fy_val"] or "").strip()
        },
        reverse=True,
    )
    fy_options = [y for y in available_fys if y] or [current_default_fy()]

    fy_col, _ = st.columns([1.4, 3.6])
    selected_fy = fy_col.selectbox(
        "Filter by Fiscal Year",
        options=fy_options,
        index=0,
        key=f"fy_filter_{body_key}",
    )

    m_fy_clause, m_fy_params = fy_sql_filter(selected_fy, alias="m")
    m_combined_clause = f"({m_b_clause}) AND ({m_fy_clause})"
    m_combined_params = list(m_b_params) + list(m_fy_params)

    s_fy_clause, s_fy_params = spending_fy_sql_filter(selected_fy, s_alias="s", m_alias="m")
    s_combined_clause = f"({s_b_clause}) AND ({s_fy_clause})"
    s_combined_params = list(s_b_params) + list(s_fy_params)

    ordered_meetings = conn.execute(
        f"SELECT m.* FROM meetings m WHERE {m_combined_clause} ORDER BY m.meeting_date DESC, m.id DESC",
        m_combined_params,
    ).fetchall()

    total_alerts_cnt = sum(len(json.loads(m["alerts_json"] or "[]")) for m in ordered_meetings)

    df_all_spend = pd.read_sql_query(
        f"""
        SELECT s.vendor, s.amount_usd, s.meeting_date, s.body_name, s.purpose
        FROM spending s
        LEFT JOIN meetings m ON s.meeting_id = m.id
        WHERE s.amount_usd > 0 AND ({s_combined_clause})
        """,
        conn,
        params=s_combined_params,
    )

    total_spend_amt = float(df_all_spend["amount_usd"].sum()) if not df_all_spend.empty else 0.0
    reported_budget, budget_context, budget_source = get_reported_budget(ordered_meetings)

    split_flags_cnt = 0
    rollup_rows = []
    if not df_all_spend.empty:
        df_all_spend["norm_vendor"] = df_all_spend["vendor"].str.strip().str.upper()
        for _, grp in df_all_spend.groupby("norm_vendor"):
            payments = len(grp)
            total_amt = float(grp["amount_usd"].sum())
            max_single = float(grp["amount_usd"].max())
            display_v = grp["vendor"].iloc[0]
            dates_str = ", ".join(sorted(set(grp["meeting_date"].astype(str)), reverse=True))
            is_split_flag = payments >= 2 and max_single < bid_threshold and total_amt >= bid_threshold
            if is_split_flag:
                split_flags_cnt += 1
            status_flag = "Potential Split" if is_split_flag else ("Repeat Vendor" if payments >= 2 else "Single Item")
            rollup_rows.append({
                "Status": status_flag,
                "Vendor / Recipient": display_v,
                "Payments": payments,
                "Cumulative Total": total_amt,
                "Largest Single Item": max_single,
                "Meetings": dates_str,
            })

    fy_suffix = f" ({selected_fy})"
    m1, m2, m3, m4 = st.columns(4)
    m1.metric(f"Briefings{fy_suffix}", len(ordered_meetings))
    m2.metric(f"Watchdog Alerts{fy_suffix}", total_alerts_cnt)
    m3.metric(f"FY Spending{fy_suffix}", f"${total_spend_amt:,.0f}")
    m4.metric(f"Potential Splits{fy_suffix}", split_flags_cnt)

    with st.expander(f"Meeting Briefings ({len(ordered_meetings)}){fy_suffix}", expanded=False):
        c_search, c_type, c_sort, c_exp = st.columns([2.3, 1.1, 1.3, 1.0])
        briefing_search = c_search.text_input(
            "Search briefings",
            placeholder="Search topic, zoning, grant, vendor, or date...",
            label_visibility="collapsed",
            key=f"bsearch_{body_key}",
        )
        doc_type_filter = c_type.selectbox(
            "Document Type",
            ["All Types", "Minutes", "Agendas"],
            label_visibility="collapsed",
            key=f"doctype_{body_key}",
        )
        sort_choice = c_sort.selectbox(
            "Sort by",
            ["Meeting Date (Newest)", "Most Recently Analyzed"],
            index=0,
            label_visibility="collapsed",
            key=f"sort_{body_key}",
        )
        expand_mode = c_exp.selectbox(
            "Cards",
            ["Collapse All", "Top Only", "Expand All"],
            label_visibility="collapsed",
            key=f"exp_{body_key}",
        )
        only_with_alerts = st.checkbox("Alerts only", value=False, key=f"alertonly_{body_key}")

        if sort_choice == "Most Recently Analyzed":
            sorted_meetings = sorted(
                ordered_meetings,
                key=lambda r: (r["id"] or 0, r["meeting_date"] or ""),
                reverse=True,
            )
        else:
            sorted_meetings = sorted(
                ordered_meetings,
                key=lambda r: (r["meeting_date"] or "", r["id"] or 0),
                reverse=True,
            )

        search_q = briefing_search.strip().lower()
        filtered_meetings = []
        for m in sorted_meetings:
            doc_kind = classify_meeting_doc_type(m)
            if doc_type_filter == "Minutes" and doc_kind != "Minutes":
                continue
            if doc_type_filter == "Agendas" and doc_kind != "Agenda":
                continue
            alerts_raw = json.loads(m["alerts_json"] or "[]")
            if only_with_alerts and len(alerts_raw) == 0:
                continue
            if search_q:
                haystack = " ".join([
                    m["meeting_date"] or "",
                    m["fiscal_year"] or "",
                    m["body_name"] or "",
                    m["source_title"] or "",
                    m["executive_summary"] or "",
                    m["alerts_json"] or "",
                    doc_kind,
                ]).lower()
                if search_q not in haystack:
                    continue
            filtered_meetings.append(m)

        minutes_list = [m for m in filtered_meetings if classify_meeting_doc_type(m) == "Minutes"]
        agendas_list = [m for m in filtered_meetings if classify_meeting_doc_type(m) == "Agenda"]

        st.caption(
            f"Showing {len(filtered_meetings)} of {len(sorted_meetings)} briefings{fy_suffix} "
            f"({len(minutes_list)} Minutes • {len(agendas_list)} Agendas)"
        )

        if not filtered_meetings:
            st.info(f"No {section_label} briefings available{fy_suffix} yet.")

        def _render_group(group_label: str, group_items: list):
            if not group_items:
                return
            st.markdown(f"**{group_label} ({len(group_items)})**")
            for idx_m, m in enumerate(group_items):
                _render_single_briefing_card(
                    conn=conn,
                    m=m,
                    body_key=body_key,
                    expand_mode=expand_mode,
                    idx_m=idx_m,
                    host_unlocked=host_unlocked,
                )

        if doc_type_filter == "All Types":
            _render_group("Minutes", minutes_list)
            _render_group("Agendas", agendas_list)
        elif doc_type_filter == "Minutes":
            _render_group("Minutes", minutes_list)
        else:
            _render_group("Agendas", agendas_list)

    render_attendance_section(
        conn=conn,
        body_key=body_key,
        section_label=section_label,
        selected_fy=selected_fy,
        fy_suffix=fy_suffix,
        host_unlocked=host_unlocked,
    )

    render_reported_budget_card(
        section_label=section_label,
        fy_suffix=fy_suffix,
        actual_spent=total_spend_amt,
        reported_budget=reported_budget,
        budget_context=budget_context,
        budget_source=budget_source,
    )

    with st.expander(f"Spending & Votes Records{fy_suffix}", expanded=False):
        col_m, col_v = st.columns(2)

        with col_m:
            st.markdown("**Spending Items**")
            vendor_search = st.text_input("Filter spending by vendor, purpose, or fund", key=f"vsearch_{body_key}")
            query_m = f"""
                SELECT
                    s.meeting_date AS Date,
                    COALESCE(NULLIF(s.fiscal_year, ''), NULLIF(m.fiscal_year, ''), '') AS Fiscal_Year,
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
                WHERE ({s_combined_clause})
            """
            params_m = list(s_combined_params)
            if vendor_search:
                query_m += " AND (s.vendor LIKE ? OR s.purpose LIKE ? OR s.funding_source LIKE ?)"
                like = f"%{vendor_search}%"
                params_m.extend([like, like, like])
            query_m += " ORDER BY s.meeting_date DESC, s.amount_usd DESC"

            df_spending = pd.read_sql_query(query_m, conn, params=params_m)
            if not df_spending.empty:
                df_spending["Source"] = df_spending.apply(
                    lambda r: build_deep_link(r["source_url"], r["Page"], r["Quote"]) or None,
                    axis=1,
                )
                st.metric(f"Filtered Spending Total{fy_suffix}", f"${df_spending['Amount'].sum():,.2f}")
                display_spending = df_spending[["Date", "Fiscal_Year", "Body", "Vendor", "Amount", "Purpose", "Fund", "Page", "Source"]]
                st.dataframe(
                    display_spending,
                    use_container_width=True,
                    hide_index=True,
                    column_config={
                        "Fiscal_Year": st.column_config.TextColumn("FY"),
                        "Amount": st.column_config.NumberColumn("Amount", format="$%.2f"),
                        "Page": st.column_config.NumberColumn("Page", format="p. %d"),
                        "Source": st.column_config.LinkColumn("Source Link", display_text="Open Source ↗"),
                    },
                )
            else:
                st.info(f"No {section_label} spending items recorded{fy_suffix} yet.")

        with col_v:
            st.markdown("**Recorded Votes**")
            vote_search = st.text_input("Filter votes by official name or motion", key=f"votesearch_{body_key}")
            query_v = f"""
                SELECT
                    v.meeting_date AS Date,
                    COALESCE(NULLIF(v.fiscal_year, ''), NULLIF(m.fiscal_year, ''), '') AS Fiscal_Year,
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
                WHERE ({m_combined_clause})
            """
            params_v = list(m_combined_params)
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
                st.metric(f"Filtered Vote Records{fy_suffix}", len(df_votes))
                display_votes = df_votes[["Date", "Fiscal_Year", "Body", "Official", "Vote", "Motion", "Page", "Source"]]
                st.dataframe(
                    display_votes,
                    use_container_width=True,
                    hide_index=True,
                    column_config={
                        "Fiscal_Year": st.column_config.TextColumn("FY"),
                        "Page": st.column_config.NumberColumn("Page", format="p. %d"),
                        "Source": st.column_config.LinkColumn("Source Link", display_text="Open Source ↗"),
                    },
                )
            else:
                st.info(f"No {section_label} roll-call votes recorded{fy_suffix} yet.")

    with st.expander(f"Repeat-Vendor & Contract-Splitting Radar ({split_flags_cnt} flags){fy_suffix}", expanded=False):
        flagged_only = st.checkbox("Only flagged / repeat vendors", value=False, key=f"flagonly_{body_key}")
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
            st.info(f"No {section_label} spending items recorded{fy_suffix} yet.")

    if not df_spending.empty:
        render_spending_pie_chart(df_spending, section_label, fy_suffix, key_prefix=f"{body_key}_{selected_fy}")

    render_inline_jargon_helper(api_key, town, state, key_prefix=f"inline_{body_key}", allow_custom_ai=host_unlocked)

# ==========================================
# 8. Streamlit Web UI & Professional Styling
# ==========================================
st.set_page_config(
    page_title="Fayetteville Civic Watchdog",
    page_icon="🏛️",
    layout="wide",
)

st.markdown(
    """
    <style>
    .block-container {
        padding-top: 1.35rem;
        padding-bottom: 2.25rem;
        max-width: 1280px;
    }
    .cw-banner {
        display: flex;
        align-items: center;
        justify-content: space-between;
        padding: 0.95rem 1.2rem;
        border-radius: 12px;
        background: linear-gradient(135deg, rgba(15, 23, 42, 0.04), rgba(15, 118, 110, 0.08));
        border: 1px solid rgba(148, 163, 184, 0.28);
        margin-bottom: 0.9rem;
    }
    .cw-title {
        font-size: 1.55rem;
        font-weight: 700;
        letter-spacing: -0.02em;
        margin: 0;
        line-height: 1.2;
    }
    .cw-subtitle {
        font-size: 0.88rem;
        opacity: 0.8;
        margin-top: 0.25rem;
    }
    .cw-badge {
        font-size: 0.78rem;
        font-weight: 600;
        padding: 0.3rem 0.65rem;
        border-radius: 999px;
        border: 1px solid rgba(148, 163, 184, 0.35);
        background-color: var(--secondary-background-color);
        white-space: nowrap;
    }
    [data-testid="stMetric"] {
        background-color: var(--secondary-background-color);
        border: 1px solid rgba(148, 163, 184, 0.26);
        border-radius: 10px;
        padding: 0.7rem 0.95rem;
    }
    [data-testid="stMetricLabel"],
    [data-testid="stMetricLabel"] label,
    [data-testid="stMetricLabel"] p,
    [data-testid="stMetricLabel"] span {
        color: var(--text-color) !important;
        opacity: 0.78;
        font-weight: 600 !important;
        font-size: 0.82rem !important;
    }
    [data-testid="stMetricValue"],
    [data-testid="stMetricValue"] div {
        color: var(--text-color) !important;
        font-weight: 700 !important;
        font-size: 1.35rem !important;
    }
    [data-testid="stExpander"] {
        border-radius: 10px;
        border: 1px solid rgba(148, 163, 184, 0.24);
        margin-bottom: 0.55rem;
    }
    .stTabs [data-baseweb="tab-list"] {
        gap: 0.35rem;
    }
    .stTabs [data-baseweb="tab"] {
        border-radius: 8px;
        padding: 0.45rem 0.85rem;
        font-weight: 600;
    }
    .cw-footer {
        margin-top: 2.2rem;
        padding-top: 0.85rem;
        border-top: 1px solid rgba(148, 163, 184, 0.24);
        opacity: 0.78;
        font-size: 0.82rem;
    }
    </style>
    """,
    unsafe_allow_html=True,
)

conn = get_db()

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

town = get_setting(conn, "town", DEFAULT_TOWN)
state = get_setting(conn, "state", DEFAULT_STATE)
council_url = get_setting(conn, "council_url", DEFAULT_COUNCIL_MINUTES_URL)
council_agenda_url = get_setting(conn, "council_agenda_url", DEFAULT_COUNCIL_AGENDA_URL)
school_url = get_setting(conn, "school_url", DEFAULT_SCHOOL_URL)
bid_threshold = int(get_setting(conn, "bid_threshold", "25000") or 25000)

with st.sidebar:
    st.markdown("### Host Access")

    if not is_host_unlocked():
        with st.form("host_unlock_form", clear_on_submit=False):
            pin_attempt = st.text_input(
                "Host Passcode",
                type="password",
                help="Enter APP_ACCESS_PIN and click Unlock Host Tools.",
            )
            submitted_pin = st.form_submit_button("Unlock Host Tools", use_container_width=True)
        if submitted_pin:
            st.session_state["host_secret_pin"] = (pin_attempt or "").strip()
            if not resolve_host_pin():
                st.warning("APP_ACCESS_PIN is not configured in Secrets or environment variables.")
            elif not is_host_unlocked():
                st.error("Incorrect passcode.")
            st.rerun()
    else:
        if st.button("Lock Host Tools", use_container_width=True):
            st.session_state.pop("host_secret_pin", None)
            st.rerun()

    host_unlocked = is_host_unlocked()
    if host_unlocked:
        st.success("Host Tools Unlocked")
        with st.expander("1. AI Key & Resident Info", expanded=False):
            api_key_input = st.text_input(
                "Gemini API Key (optional override)",
                value=get_setting(conn, "api_key", ""),
                type="password",
            )
            town_in = st.text_input("Town / City", value=town)
            state_in = st.text_input("State", value=state)
            requester_name = st.text_input("Your Name (Comments / FOIA)", value=get_setting(conn, "requester_name", ""))
            custodian_email = st.text_input("Records Clerk Email", value=get_setting(conn, "custodian_email", ""))

        with st.expander("2. Fayetteville Portals & Bid Rule", expanded=False):
            council_url_in = st.text_input("BMA Minutes URL", value=council_url)
            council_agenda_url_in = st.text_input("BMA Agendas URL", value=council_agenda_url)
            school_url_in = st.text_input("School Board (FCS) URL", value=school_url)
            bid_threshold_in = st.number_input(
                "Competitive Bid Threshold ($)",
                min_value=1000,
                max_value=250000,
                value=bid_threshold,
                step=5000,
            )

        with st.expander("3. Email (SMTP) Setup", expanded=False):
            smtp_host = st.text_input("SMTP Host", value=get_setting(conn, "smtp_host", "smtp.gmail.com"))
            smtp_port = st.text_input("SMTP Port", value=get_setting(conn, "smtp_port", "587"))
            smtp_user = st.text_input("Your Email Address", value=get_setting(conn, "smtp_user", ""))
            smtp_pass = st.text_input("SMTP / App Password", value=get_setting(conn, "smtp_pass", ""), type="password")

        if st.button("Save Host Settings", type="primary", use_container_width=True):
            for k, v in {
                "api_key": api_key_input.strip(),
                "town": town_in,
                "state": state_in,
                "requester_name": requester_name,
                "custodian_email": custodian_email,
                "council_url": council_url_in,
                "council_agenda_url": council_agenda_url_in,
                "school_url": school_url_in,
                "bid_threshold": str(bid_threshold_in),
                "smtp_host": smtp_host,
                "smtp_port": smtp_port,
                "smtp_user": smtp_user,
                "smtp_pass": smtp_pass,
            }.items():
                set_setting(conn, k, v)
            st.success("Settings saved.")
            st.rerun()

        with st.expander("4. Backups & Exports", expanded=False):
            if Path(DB_PATH).exists():
                st.download_button(
                    "Backup Database (.db)",
                    data=Path(DB_PATH).read_bytes(),
                    file_name=f"civic_watchdog_backup_{datetime.now().strftime('%Y%m%d')}.db",
                    mime="application/octet-stream",
                    use_container_width=True,
                )
            df_exp_spend = pd.read_sql_query("SELECT * FROM spending ORDER BY meeting_date DESC", conn)
            if not df_exp_spend.empty:
                st.download_button(
                    "Export Spending (.csv)",
                    data=df_exp_spend.to_csv(index=False).encode("utf-8"),
                    file_name=f"{town.lower()}_spending_{datetime.now().strftime('%Y%m%d')}.csv",
                    mime="text/csv",
                    use_container_width=True,
                )
            df_exp_votes = pd.read_sql_query("SELECT * FROM votes ORDER BY meeting_date DESC", conn)
            if not df_exp_votes.empty:
                st.download_button(
                    "Export Votes (.csv)",
                    data=df_exp_votes.to_csv(index=False).encode("utf-8"),
                    file_name=f"{town.lower()}_votes_{datetime.now().strftime('%Y%m%d')}.csv",
                    mime="text/csv",
                    use_container_width=True,
                )

api_key = resolve_host_api_key(conn)

st.markdown(
    f"""
    <div class="cw-banner">
        <div>
            <div class="cw-title">{town} Civic Watchdog</div>
            <div class="cw-subtitle">Municipal &amp; School Board Transparency Tracker &bull; {town}, {state}</div>
        </div>
        <div class="cw-badge">FY Window: Jul 1 &ndash; Jun 30</div>
    </div>
    """,
    unsafe_allow_html=True,
)

if st.session_state.get("flash_notice"):
    st.toast(st.session_state["flash_notice"])
    st.info(st.session_state.pop("flash_notice"))

tab_labels = [
    "Overview",
    "BMA (Mayor & Aldermen)",
    "School Board (FCS)",
    "Civic Glossary",
]
if host_unlocked:
    tab_labels.extend([
        "Scan & Ingest (Host)",
        "Draft Comment (Host)",
        "Open Records (Host)",
        "Ask the Record (Host)",
    ])

tabs = st.tabs(tab_labels)
tab_overview, tab_bma, tab_school, tab_glossary = tabs[0], tabs[1], tabs[2], tabs[3]

# ==========================================
# TAB 0: Overview (First-Arrival Landing)
# ==========================================
with tab_overview:
    render_overview_tab(conn=conn, town=town, state=state, bid_threshold=bid_threshold)

# ==========================================
# TAB 1: Board of Mayor & Aldermen (BMA)
# ==========================================
with tab_bma:
    render_body_workspace(
        conn=conn,
        api_key=api_key,
        town=town,
        state=state,
        body_key="bma",
        section_label="Board of Mayor & Aldermen",
        bid_threshold=bid_threshold,
        host_unlocked=host_unlocked,
    )

# ==========================================
# TAB 2: Fayetteville City Schools (FCS)
# ==========================================
with tab_school:
    render_body_workspace(
        conn=conn,
        api_key=api_key,
        town=town,
        state=state,
        body_key="school",
        section_label="School Board (FCS)",
        bid_threshold=bid_threshold,
        host_unlocked=host_unlocked,
    )

# ==========================================
# TAB 3: Civic Glossary
# ==========================================
with tab_glossary:
    st.subheader("Civic, Budget & Zoning Glossary")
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

# ==========================================
# SECRET HOST TABS (Only visible when host_unlocked == True)
# ==========================================
if host_unlocked:
    tab_ingest, tab_comments, tab_foia, tab_ask = tabs[4], tabs[5], tabs[6], tabs[7]

    with tab_ingest:
        col_portal, col_upload = st.columns([1.25, 1.0])

        with col_portal:
            with st.container(border=True):
                st.subheader("Portal Scanner & Direct Link")
                st.caption("Scan Fayetteville's BMA minutes/agendas and School Board portals, or analyze a single URL.")

                scan_b1, scan_b2 = st.columns([2.2, 1.0])
                run_all_scan = scan_b1.button("Scan All Fayetteville Portals", type="primary", use_container_width=True)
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
                                st.warning(f"Already analyzed: **{dup_u['body_name']} ({dup_u['meeting_date']})**.")
                            else:
                                part, c_hash, is_pdf, final_url = fetch_and_prepare_url(target_u)
                                if is_pdf or len(str(part)) > 300:
                                    dup_h = find_existing_meeting(conn, content_hash=c_hash)
                                    if dup_h and not st.session_state.get("force_up", False):
                                        st.warning(f"Duplicate file already saved: **{dup_h['body_name']} ({dup_h['meeting_date']})**.")
                                    elif not api_key:
                                        st.error("Set GEMINI_API_KEY in Secrets or sidebar first.")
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
                    scan_fys = sorted(
                        {item.get("fy_hint", "") for item in st.session_state["discovered_links"] if item.get("fy_hint")},
                        reverse=True,
                    )
                    scan_fy_options = scan_fys if scan_fys else [current_default_fy()]
                    opt_y, opt_c1, opt_c2 = st.columns([1.4, 1.3, 1.3])
                    portal_fy_filter = opt_y.selectbox(
                        "Scan Fiscal Year",
                        options=scan_fy_options,
                        index=0,
                        label_visibility="collapsed",
                        key="portal_fy_sel",
                    )
                    hide_done = opt_c1.checkbox("Show only new", value=False, key="hide_done_chk")
                    auto_after_scan = opt_c2.checkbox(
                        "Auto-run on scans",
                        value=st.session_state.get("auto_analyze_on_scan", False),
                        key="auto_scan_chk",
                    )
                    st.session_state["auto_analyze_on_scan"] = auto_after_scan

                    fy_scoped_links = [
                        item for item in st.session_state["discovered_links"]
                        if item.get("fy_hint") == portal_fy_filter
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
                        item for item in fy_scoped_links
                        if not is_already_analyzed(item)
                    ]

                    act_col1, act_col2 = st.columns([2.0, 1.4])
                    act_col1.caption(f"{len(fy_scoped_links)} matching &bull; **{len(new_items)} unanalyzed**")
                    run_batch = act_col2.button(
                        f"Auto-Analyze ({len(new_items)})",
                        type="primary",
                        disabled=(len(new_items) == 0),
                        use_container_width=True,
                        key="btn_batch_new",
                    )

                    trigger_batch = run_batch or st.session_state.pop("trigger_auto_batch", False)
                    if trigger_batch and new_items:
                        if not api_key:
                            st.error("Set GEMINI_API_KEY in Secrets or sidebar first.")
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
                        item for item in fy_scoped_links
                        if not (hide_done and is_already_analyzed(item))
                    ]
                    with st.container(height=290):
                        for idx, item in enumerate(links_to_show):
                            already = is_already_analyzed(item)
                            status_tag = "Analyzed" if already else "NEW"
                            fy_badge = f" `[{item['fy_hint']}]`" if item.get("fy_hint") else ""
                            date_note = f" *({item['date_hint']})*" if item.get("date_hint") else ""
                            c1, c2 = st.columns([4.2, 1.2])
                            c1.markdown(f"`{status_tag}`{fy_badge} **[{item['portal']}]** [{item['title']}]({item['url']}){date_note}")
                            if c2.button("Re-run" if already else "Analyze", key=f"dl_{idx}", disabled=(already and not st.session_state.get("force_up", False))):
                                if not api_key:
                                    st.error("Set GEMINI_API_KEY in Secrets or sidebar first.")
                                else:
                                    try:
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
                                    except Exception as exc:
                                        st.error(f"Could not analyze '{item['title']}': {exc}")

        with col_upload:
            with st.container(border=True):
                st.subheader("Upload PDF or Paste Text")
                st.caption("Analyze a local agenda/minutes PDF or paste text directly.")
                uploaded_pdf = st.file_uploader("Upload PDF packet", type=["pdf"])
                st.checkbox("Allow re-analyzing duplicates", value=False, key="force_up")

                if uploaded_pdf and st.button("Analyze Uploaded PDF", type="primary"):
                    if not api_key:
                        st.error("Set GEMINI_API_KEY in Secrets or sidebar first.")
                    else:
                        raw_bytes = uploaded_pdf.read()
                        c_hash = compute_hash(raw_bytes)
                        dup = find_existing_meeting(conn, content_hash=c_hash)
                        if dup and not st.session_state.get("force_up", False):
                            st.warning(
                                f"Duplicate blocked: Already analyzed as **{dup['body_name']} ({dup['meeting_date']})**."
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
                        st.error("Set GEMINI_API_KEY in Secrets or sidebar first.")
                    else:
                        c_hash = compute_hash(pasted_text)
                        dup = find_existing_meeting(conn, content_hash=c_hash)
                        if dup and not st.session_state.get("force_up", False):
                            st.warning(f"Duplicate blocked: Already saved under **{dup['body_name']} ({dup['meeting_date']})**.")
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

        with st.expander("All Bodies Combined Archive", expanded=False):
            render_body_workspace(
                conn=conn,
                api_key=api_key,
                town=town,
                state=state,
                body_key="all",
                section_label="All Bodies Combined",
                bid_threshold=bid_threshold,
                host_unlocked=host_unlocked,
            )

    with tab_comments:
        st.subheader("Draft a Fact-Backed Public Comment")
        c_topic = st.text_input("Agenda Item or Issue", placeholder="e.g., Proposed consulting contract or budget amendment")
        c_stance = st.text_area("Your Position & Questions", placeholder="e.g., Ask whether competitive bids were sought...")
        c_minutes = st.slider("Speaking Time Limit (minutes)", 1, 5, 2)

        if st.button("Draft Spoken Comment", type="primary"):
            if not api_key or not c_topic:
                st.error("Set GEMINI_API_KEY and enter an agenda item or issue.")
            else:
                votes_ctx = [dict(r) for r in conn.execute("SELECT meeting_date, fiscal_year, body_name, official_name, motion_summary, vote FROM votes ORDER BY meeting_date DESC LIMIT 50").fetchall()]
                spend_ctx = [dict(r) for r in conn.execute("SELECT meeting_date, fiscal_year, body_name, vendor, amount_usd, purpose FROM spending ORDER BY meeting_date DESC LIMIT 50").fetchall()]
                target_words = c_minutes * 130
                prompt = f"""
                Write a clear, respectful, firm public comment for a resident speaking at a {town}, {state} public meeting.
                Speaker Name: {get_setting(conn, "requester_name", "[Resident Name]")}
                Topic: {c_topic}
                Stance: {c_stance}
                Target Length: ~{target_words} words ({c_minutes} minutes spoken aloud).
                Tracked Spending: {json.dumps(spend_ctx)}
                Tracked Votes: {json.dumps(votes_ctx)}
                """
                with st.spinner("Drafting remarks..."):
                    res = run_gemini_text(api_key=api_key, contents=prompt)
                    st.session_state["draft_comment"] = res.text

        if st.session_state.get("draft_comment"):
            st.text_area("Review & Edit Your Remarks", value=st.session_state["draft_comment"], height=280)

    with tab_foia:
        col_draft, col_queue = st.columns([1, 1.3])
        with col_draft:
            with st.container(border=True):
                st.subheader("Stage a Public Records Request")
                foia_to = st.text_input("Records Custodian Email", value=get_setting(conn, "custodian_email", ""))
                foia_records = st.text_area("Records Requested", height=150)
                followup_days = st.number_input("Follow-up reminder (days)", min_value=1, max_value=30, value=7)

                if st.button("Generate & Stage Draft", type="primary", use_container_width=True):
                    if not api_key or not foia_records:
                        st.error("Set GEMINI_API_KEY and describe the records requested.")
                    else:
                        tpra_note = (
                            "Cite the Tennessee Public Records Act (T.C.A. § 10-7-503 et seq.), including the 7-business-day response requirement under T.C.A. § 10-7-503(a)(2)(B)."
                            if state.strip().lower() in ("tennessee", "tn")
                            else f"Cite {state}'s open records statute accurately."
                        )
                        prompt = f"""
                        Draft a formal public records request for {town}, {state}.
                        {tpra_note}
                        Requester Name: {get_setting(conn, "requester_name", "[Your Name], Tennessee Citizen")}
                        Records Requested: {foia_records}
                        Return ONLY the plain-text email body.
                        """
                        with st.spinner("Drafting request..."):
                            body = run_gemini_text(api_key=api_key, contents=prompt).text
                            due = (datetime.now() + timedelta(days=int(followup_days))).strftime("%Y-%m-%d")
                            conn.execute(
                                """INSERT INTO outbound_queue (action_type, recipient_email, subject, body, status, followup_due_date, created_at)
                                   VALUES (?, ?, ?, ?, 'PENDING_APPROVAL', ?, ?)""",
                                ("FOIA_INITIAL", foia_to, f"Public Records Request — {foia_records[:45]}", body, due, datetime.now().isoformat()),
                            )
                            conn.commit()
                            st.success("Staged in Approval Queue.")
                            st.rerun()

        with col_queue:
            st.subheader("Approval Queue & Tracker")
            for item in conn.execute("SELECT * FROM outbound_queue ORDER BY id DESC").fetchall():
                with st.expander(f"#{item['id']} | {item['status']} — {item['subject']}", expanded=False):
                    st.code(item["body"], language=None)
                    if item["status"] == "PENDING_APPROVAL":
                        if st.button("Mark Sent", key=f"man_{item['id']}"):
                            conn.execute("UPDATE outbound_queue SET status='SENT', sent_at=? WHERE id=?", (datetime.now().isoformat(), item["id"]))
                            conn.commit()
                            st.rerun()

    with tab_ask:
        st.subheader(f"Ask the {town} Record")
        ask_fys_rows = conn.execute("SELECT meeting_date, fiscal_year, source_title FROM meetings").fetchall()
        ask_fy_list = sorted(
            {
                normalize_fy_label(r["fiscal_year"], r["meeting_date"], r["source_title"])
                for r in ask_fys_rows
            },
            reverse=True,
        )
        ask_fy_options = [y for y in ask_fy_list if y] or [current_default_fy()]
        ask_selected_fy = st.selectbox("Scope Question to Fiscal Year", options=ask_fy_options, index=0, key="ask_fy_sel")
        question = st.text_input("Your Question", placeholder="Ask anything about local spending, votes, zoning, or contracts...")
        if st.button("Search Local Archive", type="primary"):
            if not api_key or not question.strip():
                st.error("Set GEMINI_API_KEY and enter a question.")
            else:
                afy_clause, afy_params = fy_sql_filter(ask_selected_fy, alias="m")
                m_ctx = [dict(r) for r in conn.execute(f"SELECT m.meeting_date, m.fiscal_year, m.body_name, m.source_title, m.source_url, m.adopted_budget_usd, m.budget_context, m.executive_summary, m.alerts_json FROM meetings m WHERE {afy_clause} ORDER BY m.meeting_date DESC LIMIT 40", afy_params).fetchall()]
                s_ctx = [dict(r) for r in conn.execute(f"SELECT s.meeting_date, s.fiscal_year, s.body_name, s.vendor, s.amount_usd, s.purpose, s.funding_source, s.page_number FROM spending s LEFT JOIN meetings m ON s.meeting_id = m.id WHERE {afy_clause} ORDER BY s.meeting_date DESC LIMIT 200", afy_params).fetchall()]
                v_ctx = [dict(r) for r in conn.execute(f"SELECT v.meeting_date, v.fiscal_year, v.body_name, v.official_name, v.motion_summary, v.vote, v.page_number FROM votes v LEFT JOIN meetings m ON v.meeting_id = m.id WHERE {afy_clause} ORDER BY v.meeting_date DESC LIMIT 250", afy_params).fetchall()]
                q_prompt = f"""
                Answer strictly using ONLY the local {town}, {state} municipal archive below (Fiscal Year filter: {ask_selected_fy}).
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
# 9. Footer
# ==========================================
st.markdown(
    f"""
    <div class="cw-footer">
        <strong>{town} Civic Watchdog</strong> &bull; Fiscal years follow July 1 &ndash; June 30. Summaries and extractions are derived from official public records and should be verified against linked source documents.
    </div>
    """,
    unsafe_allow_html=True,
)