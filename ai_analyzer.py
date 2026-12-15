from pydantic import BaseModel, Field
from google import genai
from google.genai import types

MODEL_ID = "gemini-3.5-flash-lite"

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
