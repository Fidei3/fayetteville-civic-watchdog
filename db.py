import re
import hashlib
import sqlite3
from datetime import datetime
from pathlib import Path
from urllib.parse import urlparse, urlunparse
import pandas as pd

DB_PATH = "civic_watchdog.db"
UPLOAD_DIR = Path("saved_packets")
UPLOAD_DIR.mkdir(exist_ok=True)

MONTH_NAME_TO_NUM = {
    "january": 1, "jan": 1, "february": 2, "feb": 2, "march": 3, "mar": 3,
    "april": 4, "apr": 4, "may": 5, "june": 6, "jun": 6,
    "july": 7, "jul": 7, "august": 8, "aug": 8, "september": 9, "sep": 9, "sept": 9,
    "october": 10, "oct": 10, "november": 11, "nov": 11, "december": 12, "dec": 12,
}

NON_MEMBER_KEYWORDS = (
    "guest", "special guest", "visitor", "public comment", "citizen", "resident",
    "presenter", "presentation", "consultant", "vendor", "contractor",
    "staff", "employee", "director", "chief", "attorney", "counsel", "lawyer",
    "clerk", "recorder", "finance", "superintendent", "principal", "student",
    "audience", "speaker", "deputation", "observer", "media", "press",
)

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

def checkpoint_db(db_path: str = DB_PATH) -> tuple:
    conn = sqlite3.connect(db_path)
    try:
        row = conn.execute("PRAGMA wal_checkpoint(TRUNCATE);").fetchone()
        return tuple(row) if row else (0, 0, 0)
    finally:
        conn.close()

def get_db_connection(db_path: str = DB_PATH) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn

def compute_hash(data: bytes | str) -> str:
    if isinstance(data, str):
        data = data.encode("utf-8", errors="ignore")
    return hashlib.sha256(data).hexdigest()

def normalize_url(u: str) -> str:
    if not u:
        return ""
    parsed = urlparse(u.strip())
    clean_query = "&".join(
        p for p in parsed.query.split("&") if p and not p.lower().startswith("t=")
    )
    return urlunparse((parsed.scheme, parsed.netloc.lower(), parsed.path.rstrip("/"), "", clean_query, ""))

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

def classify_meeting_doc_type(meeting_row) -> str:
    title = (meeting_row["source_title"] or "").lower()
    url = (meeting_row["source_url"] or "").lower()
    summary = (meeting_row["executive_summary"] or "").lower()
    combined = f"{title} {url}"
    if "agenda" in combined and "minute" not in combined:
        return "Agenda"
    if "minute" in combined or "agenda" in title or "minute" in title:
        return "Minutes" if "minute" in (title if "minute" in title else combined) else "Agenda"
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
    return (not low) or any(kw in low for kw in NON_MEMBER_KEYWORDS)

def body_sql_filter(body_key: str, s_alias: str = "s", m_alias: str = "m") -> tuple[str, list]:
    col_body = f"LOWER(COALESCE(NULLIF({s_alias}.body_name, ''), COALESCE({m_alias}.body_name, '')))"
    col_title = f"LOWER(COALESCE({m_alias}.source_title, ''))"
    col_url = f"LOWER(COALESCE({m_alias}.source_url, ''))"
    if body_key == "bma":
        return (
            f"({col_body} LIKE '%mayor%' OR {col_body} LIKE '%alderman%' OR {col_body} LIKE '%aldermen%' "
            f"OR {col_body} LIKE '%bma%' OR {col_body} LIKE '%council%' OR {col_url} LIKE '%fayettevilletn.com%' "
            f"OR {col_title} LIKE '%bma%')"
        ), []
    if body_key == "school":
        return (
            f"({col_body} LIKE '%school%' OR {col_body} LIKE '%education%' OR {col_body} LIKE '%fcs%' "
            f"OR {col_url} LIKE '%fcsboe.org%' OR {col_title} LIKE '%school%' OR {col_title} LIKE '%fcs%')"
        ), []
    return "1=1", []

def meeting_body_sql_filter(body_key: str, alias: str = "m") -> tuple[str, list]:
    col_body = f"LOWER(COALESCE({alias}.body_name, ''))"
    col_title = f"LOWER(COALESCE({alias}.source_title, ''))"
    col_url = f"LOWER(COALESCE({alias}.source_url, ''))"
    if body_key == "bma":
        return (
            f"({col_body} LIKE '%mayor%' OR {col_body} LIKE '%alderman%' OR {col_body} LIKE '%aldermen%' "
            f"OR {col_body} LIKE '%bma%' OR {col_body} LIKE '%council%' OR {col_url} LIKE '%fayettevilletn.com%' "
            f"OR {col_title} LIKE '%bma%')"
        ), []
    if body_key == "school":
        return (
            f"({col_body} LIKE '%school%' OR {col_body} LIKE '%education%' OR {col_body} LIKE '%fcs%' "
            f"OR {col_url} LIKE '%fcsboe.org%' OR {col_title} LIKE '%school%' OR {col_title} LIKE '%fcs%')"
        ), []
    return "1=1", []

def fy_sql_filter(selected_fy: str, alias: str = "m") -> tuple[str, list]:
    fy = (selected_fy or "").strip() or current_default_fy()
    return f"(COALESCE({alias}.fiscal_year, '') = ?)", [fy]

def spending_fy_sql_filter(selected_fy: str, s_alias: str = "s", m_alias: str = "m") -> tuple[str, list]:
    fy = (selected_fy or "").strip() or current_default_fy()
    return f"(COALESCE(NULLIF({s_alias}.fiscal_year, ''), NULLIF({m_alias}.fiscal_year, ''), '') = ?)", [fy]

def get_all_available_fys(conn) -> list[str]:
    m_rows = conn.execute("SELECT meeting_date, fiscal_year, source_title FROM meetings").fetchall()
    s_rows = conn.execute(
        "SELECT s.meeting_date, COALESCE(NULLIF(s.fiscal_year, ''), NULLIF(m.fiscal_year, '')) AS fy_val FROM spending s LEFT JOIN meetings m ON s.meeting_id = m.id"
    ).fetchall()
    fys = {normalize_fy_label(r["fiscal_year"], r["meeting_date"], r["source_title"]) for r in m_rows} | {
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
        f"SELECT m.id, m.meeting_date, m.fiscal_year, m.body_name, m.source_title, m.source_url, m.executive_summary FROM meetings m WHERE {fy_clause}",
        fy_params,
    ).fetchall()
    counts = {"total": len(rows), "minutes": 0, "agendas": 0, "bma_minutes": 0, "bma_agendas": 0, "school_minutes": 0, "school_agendas": 0}
    for r in rows:
        doc_type = classify_meeting_doc_type(r)
        body_l = " ".join([(r["body_name"] or "").lower(), (r["source_title"] or "").lower(), (r["source_url"] or "").lower()])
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
    if body_key not in ("bma", "school"):
        return {}
    rows = conn.execute(
        "SELECT official_name, term_start_date FROM official_roster WHERE body_key = ? AND active = 1 ORDER BY official_name",
        (body_key,),
    ).fetchall()
    roster = {}
    for r in rows:
        disp = " ".join((r["official_name"] or "").strip().split())
        ckey = canonical_member_key(disp)
        if ckey:
            roster[ckey] = {"name": disp, "term_start": (r["term_start_date"] or "").strip()}
    return roster

def compute_attendance_summary_df(conn, body_key: str, selected_fy: str) -> tuple[pd.DataFrame, int]:
    m_b_clause, m_b_params = meeting_body_sql_filter(body_key, alias="m")
    fy_clause, fy_params = fy_sql_filter(selected_fy, alias="m")
    meetings_rows = conn.execute(
        f"""
        SELECT m.id, m.meeting_date, m.fiscal_year, m.body_name,
               m.source_title, m.source_url, m.executive_summary
        FROM meetings m
        WHERE ({m_b_clause}) AND ({fy_clause})
        ORDER BY m.meeting_date ASC, m.id ASC
        """,
        list(m_b_params) + list(fy_params),
    ).fetchall()

    # Exclude Agendas so upcoming/proposed agendas never inflate meeting counts or absences
    minutes_rows = [r for r in meetings_rows if classify_meeting_doc_type(r) != "Agenda"]
    minutes_by_id = {r["id"]: r for r in minutes_rows}

    fy_meeting_dates = sorted({(r["meeting_date"] or "").strip() for r in minutes_rows if (r["meeting_date"] or "").strip()})
    minutes_keys_ordered = []
    seen_m_keys = set()
    for r in minutes_rows:
        m_dt = (r["meeting_date"] or "").strip()
        m_key = m_dt or f"id:{r['id']}"
        if m_key not in seen_m_keys:
            seen_m_keys.add(m_key)
            minutes_keys_ordered.append((m_key, m_dt))

    total_meetings = len(minutes_keys_ordered)

    att_rows = conn.execute(
        """
        SELECT a.official_name, a.status, a.meeting_date, a.meeting_id,
               COALESCE(a.body_name, '') AS body_name,
               COALESCE(a.fiscal_year, '') AS att_fy,
               COALESCE(m.fiscal_year, '') AS mtg_fy
        FROM attendance a
        LEFT JOIN meetings m ON a.meeting_id = m.id
        """,
    ).fetchall()

    m_body_map = {
        r["id"]: (((r["body_name"] or "") + " " + (r["source_title"] or "") + " " + (r["source_url"] or "")).lower())
        for r in conn.execute("SELECT id, body_name, source_title, source_url FROM meetings").fetchall()
    }
    roster_map = get_body_roster_map(conn, body_key)
    has_roster = len(roster_map) > 0

    def _matches_body_and_fy(row) -> bool:
        eff_fy = normalize_fy_label(row["att_fy"], row["mtg_fy"], row["meeting_date"])
        if eff_fy != selected_fy:
            return False
        # Skip attendance rows tied to a meeting classified as an Agenda
        mtg_id = row["meeting_id"]
        if mtg_id is not None and mtg_id not in minutes_by_id and mtg_id in m_body_map:
            return False
        if body_key not in ("bma", "school"):
            return True
        b_txt = (row["body_name"] or "").lower()
        if mtg_id in m_body_map:
            b_txt = f"{b_txt} {m_body_map[mtg_id]}"
        if body_key == "bma":
            return any(k in b_txt for k in ("mayor", "alderman", "aldermen", "bma", "council", "fayettevilletn.com"))
        return any(k in b_txt for k in ("school", "education", "fcs", "fcsboe.org"))

    filtered_att = []
    for r in att_rows:
        raw_nm = (r["official_name"] or "").strip()
        if not raw_nm or not _matches_body_and_fy(r):
            continue
        if looks_like_guest_or_non_member(raw_nm):
            continue
        filtered_att.append(r)

    if total_meetings == 0 and filtered_att:
        att_m_keys = []
        seen_att_keys = set()
        for r in filtered_att:
            m_dt = (r["meeting_date"] or "").strip()
            m_key = m_dt or f"id:{r['meeting_id']}"
            if m_key not in seen_att_keys:
                seen_att_keys.add(m_key)
                att_m_keys.append((m_key, m_dt))
        minutes_keys_ordered = att_m_keys
        fy_meeting_dates = sorted({dt for _, dt in minutes_keys_ordered if dt})
        total_meetings = len(minutes_keys_ordered)

    if total_meetings == 0 or (not filtered_att and not has_roster):
        return pd.DataFrame(columns=["Member", "Term Status", "Attended", "Absent", "Eligible Mtgs", "Attendance %"]), total_meetings

    term_overrides = {}
    for r in conn.execute("SELECT official_name, term_start_date FROM official_terms").fetchall():
        ck = canonical_member_key(r["official_name"] or "")
        if ck and (r["term_start_date"] or "").strip():
            term_overrides[ck] = (r["term_start_date"] or "").strip()
    for ck, info in roster_map.items():
        if info.get("term_start"):
            term_overrides[ck] = info["term_start"]

    official_stats = {
        ck: {"Member": info["name"], "present_meetings": set(), "absent_meetings": set(), "from_roster": True}
        for ck, info in roster_map.items()
    }

    for r in filtered_att:
        clean_name = " ".join((r["official_name"] or "").strip().split())
        ck = canonical_member_key(clean_name)
        if not ck:
            continue
        m_key = (r["meeting_date"] or "").strip() or f"id:{r['meeting_id']}"
        status_norm = " ".join((r["status"] or "").strip().lower().split())
        is_absent = any(tok in status_norm for tok in ("absent", "excused", "not present", "unexcused")) or status_norm in ("no", "n", "false", "0")

        if ck not in official_stats:
            official_stats[ck] = {
                "Member": roster_map[ck]["name"] if ck in roster_map else clean_name,
                "present_meetings": set(),
                "absent_meetings": set(),
                "from_roster": ck in roster_map,
            }
        if is_absent:
            official_stats[ck]["absent_meetings"].add(m_key)
        else:
            official_stats[ck]["present_meetings"].add(m_key)

    # For active roster members, any Minutes meeting on/after term_start where they weren't marked Present counts as Absent
    earliest_body_fy_date = fy_meeting_dates[0] if fy_meeting_dates else ""
    rows_out = []
    for ck, st_entry in official_stats.items():
        start_dt = term_overrides.get(ck, "")

        if st_entry.get("from_roster") and minutes_keys_ordered:
            for m_key, m_dt in minutes_keys_ordered:
                if start_dt and m_dt and m_dt < start_dt:
                    continue
                if m_key not in st_entry["present_meetings"]:
                    st_entry["absent_meetings"].add(m_key)

        present_cnt = len(st_entry["present_meetings"])
        absent_cnt = len(st_entry["absent_meetings"] - st_entry["present_meetings"])

        if start_dt and fy_meeting_dates:
            eligible_cnt = max(
                len([d for d in fy_meeting_dates if d >= start_dt]),
                present_cnt + absent_cnt,
                1 if (present_cnt + absent_cnt) > 0 else 0,
            )
        else:
            eligible_cnt = max(total_meetings, present_cnt + absent_cnt, 1 if (present_cnt + absent_cnt) > 0 else 0)

        is_new = bool(start_dt and earliest_body_fy_date and start_dt > earliest_body_fy_date and total_meetings > 0 and eligible_cnt < total_meetings)
        pct = round((present_cnt / eligible_cnt) * 100.0, 1) if eligible_cnt > 0 else 0.0
        rows_out.append({
            "Member": st_entry["Member"],
            "Term Status": f"New Term (since {start_dt})" if is_new else "Full FY",
            "Attended": present_cnt,
            "Absent": absent_cnt,
            "Eligible Mtgs": eligible_cnt,
            "Attendance %": pct,
        })

    df_out = pd.DataFrame(rows_out).sort_values(by=["Attendance %", "Attended", "Member"], ascending=[False, False, True])
    return df_out, total_meetings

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