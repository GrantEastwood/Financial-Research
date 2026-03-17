#!/usr/bin/env python3
"""
Financial Form Summarizer
Organizes and summarizes 10-K and 10-Q SEC filings.
Supports fetching from SEC EDGAR or parsing local HTML/text files.
"""

import argparse
import json
import re
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional
from urllib.request import Request, urlopen
from urllib.error import URLError, HTTPError


# ---------------------------------------------------------------------------
# Data structures
# ---------------------------------------------------------------------------

@dataclass
class FinancialStatement:
    revenue: Optional[float] = None
    gross_profit: Optional[float] = None
    operating_income: Optional[float] = None
    net_income: Optional[float] = None
    ebitda: Optional[float] = None
    eps_basic: Optional[float] = None
    eps_diluted: Optional[float] = None

@dataclass
class BalanceSheet:
    total_assets: Optional[float] = None
    total_liabilities: Optional[float] = None
    stockholders_equity: Optional[float] = None
    cash_and_equivalents: Optional[float] = None
    total_debt: Optional[float] = None
    current_assets: Optional[float] = None
    current_liabilities: Optional[float] = None

@dataclass
class CashFlow:
    operating_cash_flow: Optional[float] = None
    investing_cash_flow: Optional[float] = None
    financing_cash_flow: Optional[float] = None
    free_cash_flow: Optional[float] = None
    capital_expenditures: Optional[float] = None

@dataclass
class FilingSummary:
    ticker: str = ""
    company_name: str = ""
    form_type: str = ""          # "10-K" or "10-Q"
    period_of_report: str = ""
    fiscal_year_end: str = ""
    filed_date: str = ""
    cik: str = ""

    income_statement: FinancialStatement = field(default_factory=FinancialStatement)
    balance_sheet: BalanceSheet = field(default_factory=BalanceSheet)
    cash_flow: CashFlow = field(default_factory=CashFlow)

    key_risks: list[str] = field(default_factory=list)
    business_highlights: list[str] = field(default_factory=list)
    mda_summary: list[str] = field(default_factory=list)   # MD&A highlights


# ---------------------------------------------------------------------------
# SEC EDGAR helpers
# ---------------------------------------------------------------------------

EDGAR_BASE = "https://data.sec.gov"

# SEC EDGAR fair-access policy requires: "Company Name email@domain.com"
# Set via --email flag or the EDGAR_EMAIL environment variable.
_CONTACT_EMAIL: str = ""

def _headers() -> dict:
    email = _CONTACT_EMAIL or "user@example.com"
    return {"User-Agent": f"FinancialSummarizer/1.0 {email}"}


def _get(url: str, retries: int = 3, delay: float = 1.0) -> bytes:
    for attempt in range(retries):
        try:
            req = Request(url, headers=_headers())
            with urlopen(req, timeout=15) as resp:
                return resp.read()
        except (HTTPError, URLError) as exc:
            if attempt == retries - 1:
                raise
            print(f"  [retry {attempt+1}] {exc} — waiting {delay:.0f}s")
            time.sleep(delay)
            delay *= 2
    return b""


def lookup_cik(ticker: str) -> str:
    """Resolve ticker → CIK using SEC company tickers JSON."""
    print(f"Looking up CIK for {ticker}...")
    data = json.loads(_get("https://www.sec.gov/files/company_tickers.json"))
    ticker_upper = ticker.upper()
    for entry in data.values():
        if entry.get("ticker", "").upper() == ticker_upper:
            return str(entry["cik_str"]).zfill(10)
    raise ValueError(f"Ticker '{ticker}' not found in SEC database.")


def get_filings(cik: str, form_type: str = "10-K", count: int = 1) -> list[dict]:
    """Return the most recent filings of the given type for a CIK."""
    url = f"{EDGAR_BASE}/submissions/CIK{cik}.json"
    data = json.loads(_get(url))
    filings = data.get("filings", {}).get("recent", {})

    forms   = filings.get("form", [])
    dates   = filings.get("filingDate", [])
    accnums = filings.get("accessionNumber", [])
    periods = filings.get("reportDate", [])

    results = []
    for form, date, accnum, period in zip(forms, dates, accnums, periods):
        if form == form_type:
            results.append({
                "form": form,
                "filed": date,
                "accession": accnum.replace("-", ""),
                "period": period,
                "company": data.get("name", ""),
                "cik": cik,
            })
            if len(results) >= count:
                break
    return results


def fetch_filing_text(cik: str, accession: str) -> str:
    """Download the primary document text for a filing."""
    idx_url = (
        f"{EDGAR_BASE}/Archives/edgar/full-index/"
        f"{accession[:4]}/{accession[4:6]}/{accession[6:8]}/"
        f"{accession}/{accession}-index.json"
    )
    # Fallback: filing index
    idx_url2 = (
        f"https://www.sec.gov/cgi-bin/browse-edgar?action=getcompany"
        f"&CIK={cik}&type=10-K&dateb=&owner=include&count=5"
    )
    try:
        formatted_accession = f"{accession[:10]}-{accession[10:12]}-{accession[12:]}"
        idx_url = (
            f"https://www.sec.gov/Archives/edgar/data/"
            f"{int(cik)}/{accession}/{formatted_accession}-index.json"
        )
        index_data = json.loads(_get(idx_url))
        documents = index_data.get("directory", {}).get("item", [])
        # Prefer .htm or .txt primary document
        primary = None
        for doc in documents:
            name = doc.get("name", "")
            if name.endswith((".htm", ".html", ".txt")) and "index" not in name.lower():
                primary = name
                break
        if primary:
            doc_url = (
                f"https://www.sec.gov/Archives/edgar/data/"
                f"{int(cik)}/{accession}/{primary}"
            )
            return _get(doc_url).decode("utf-8", errors="replace")
    except Exception as exc:
        print(f"  Warning: could not fetch filing document ({exc})")
    return ""


# ---------------------------------------------------------------------------
# Text parsing helpers
# ---------------------------------------------------------------------------

_SCALE_MAP = {
    "billion": 1e9, "billions": 1e9,
    "million": 1e6, "millions": 1e6,
    "thousand": 1e3, "thousands": 1e3,
}

def _parse_amount(text: str) -> Optional[float]:
    """
    Extract a numeric dollar amount from a text snippet.
    Handles: $1.2 billion, $450 million, (123,456), 1,234.5
    Returns value in raw dollars (or None).
    """
    text = text.lower().strip()
    # Remove HTML tags if any
    text = re.sub(r"<[^>]+>", " ", text)

    # Negative indicated by parentheses
    negative = bool(re.search(r"\([\d,\.]+\)", text))

    # Find numeric value
    m = re.search(r"[\$]?\s*([\d,]+(?:\.\d+)?)", text)
    if not m:
        return None
    value = float(m.group(1).replace(",", ""))

    # Scale
    for word, scale in _SCALE_MAP.items():
        if word in text:
            value *= scale
            break

    return -value if negative else value


def _strip_html(html: str) -> str:
    """Very lightweight HTML → plain text."""
    text = re.sub(r"<[^>]+>", " ", html)
    text = re.sub(r"&nbsp;", " ", text)
    text = re.sub(r"&amp;", "&", text)
    text = re.sub(r"&lt;", "<", text)
    text = re.sub(r"&gt;", ">", text)
    text = re.sub(r"&#\d+;", "", text)
    text = re.sub(r"\s{2,}", " ", text)
    return text.strip()


def _extract_sentences(text: str, keywords: list[str], max_sentences: int = 5) -> list[str]:
    """Return sentences that contain any of the given keywords (case-insensitive)."""
    sentences = re.split(r"(?<=[.!?])\s+", text)
    results = []
    seen = set()
    kws = [kw.lower() for kw in keywords]
    for sent in sentences:
        sl = sent.lower()
        if any(kw in sl for kw in kws) and len(sent) > 40:
            clean = sent.strip()
            if clean not in seen:
                results.append(clean)
                seen.add(clean)
        if len(results) >= max_sentences:
            break
    return results


# ---------------------------------------------------------------------------
# Financial data extraction
# ---------------------------------------------------------------------------

_INCOME_PATTERNS = {
    "revenue": [
        r"(?:net\s+)?(?:revenues?|sales)\s*[\$\(]?\s*([\d,]+(?:\.\d+)?)",
        r"total\s+(?:net\s+)?revenues?\s*[\$\(]?\s*([\d,]+(?:\.\d+)?)",
    ],
    "gross_profit": [
        r"gross\s+(?:profit|margin)\s*[\$\(]?\s*([\d,]+(?:\.\d+)?)",
    ],
    "operating_income": [
        r"(?:income|(?:loss))\s+from\s+operations\s*[\$\(]?\s*([\d,]+(?:\.\d+)?)",
        r"operating\s+(?:income|(?:loss))\s*[\$\(]?\s*([\d,]+(?:\.\d+)?)",
    ],
    "net_income": [
        r"net\s+(?:income|(?:loss))\s*(?:attributable[^$\n]*)?\s*[\$\(]?\s*([\d,]+(?:\.\d+)?)",
    ],
    "eps_diluted": [
        r"diluted\s+(?:earnings|(?:loss))\s+per\s+(?:common\s+)?share\s*[\$\(]?\s*([\d,]+(?:\.\d+)?)",
        r"(?:earnings|(?:loss))\s+per\s+(?:diluted|common\s+diluted)\s+share\s*[\$\(]?\s*([\d,]+(?:\.\d+)?)",
    ],
}

_BALANCE_PATTERNS = {
    "total_assets": [
        r"total\s+assets\s*[\$\(]?\s*([\d,]+(?:\.\d+)?)",
    ],
    "total_liabilities": [
        r"total\s+(?:liabilities|liabilities\s+and\s+stockholders)?\s*[\$\(]?\s*([\d,]+(?:\.\d+)?)",
    ],
    "stockholders_equity": [
        r"total\s+(?:stockholders|shareholders)['\s]+equity\s*[\$\(]?\s*([\d,]+(?:\.\d+)?)",
    ],
    "cash_and_equivalents": [
        r"cash\s+and\s+(?:cash\s+)?equivalents\s*[\$\(]?\s*([\d,]+(?:\.\d+)?)",
    ],
    "current_assets": [
        r"total\s+current\s+assets\s*[\$\(]?\s*([\d,]+(?:\.\d+)?)",
    ],
    "current_liabilities": [
        r"total\s+current\s+liabilities\s*[\$\(]?\s*([\d,]+(?:\.\d+)?)",
    ],
}

_CASHFLOW_PATTERNS = {
    "operating_cash_flow": [
        r"(?:net\s+)?cash\s+(?:provided\s+by|from|used\s+in)\s+operating\s+activities\s*[\$\(]?\s*([\d,]+(?:\.\d+)?)",
    ],
    "investing_cash_flow": [
        r"(?:net\s+)?cash\s+(?:used\s+in|from|provided\s+by)\s+investing\s+activities\s*[\$\(]?\s*([\d,]+(?:\.\d+)?)",
    ],
    "financing_cash_flow": [
        r"(?:net\s+)?cash\s+(?:used\s+in|from|provided\s+by)\s+financing\s+activities\s*[\$\(]?\s*([\d,]+(?:\.\d+)?)",
    ],
    "capital_expenditures": [
        r"(?:purchases?\s+of|capital)\s+(?:property|expenditures?|plant)[^$\n]{0,40}[\$\(]?\s*([\d,]+(?:\.\d+)?)",
    ],
}


def _search_patterns(text: str, patterns: list[str], scale_hint: float = 1.0) -> Optional[float]:
    """Try each regex pattern; return the first successful numeric extraction."""
    for pat in patterns:
        m = re.search(pat, text, re.IGNORECASE)
        if m:
            raw = m.group(1).replace(",", "")
            try:
                val = float(raw) * scale_hint
                # Sanity: ignore obviously wrong tiny values for large companies
                return val
            except ValueError:
                continue
    return None


def _detect_scale(text: str) -> float:
    """
    Detect the reporting scale from common table headers like
    'in millions', 'in thousands', etc.
    """
    m = re.search(
        r"in\s+(billions?|millions?|thousands?)",
        text[:5000],
        re.IGNORECASE,
    )
    if m:
        word = m.group(1).lower()
        for key, scale in _SCALE_MAP.items():
            if word.startswith(key[:4]):
                return scale
    return 1.0  # assume raw dollars if not stated


def parse_financials(text: str) -> FilingSummary:
    """Extract financial figures and narrative from filing plain text."""
    plain = _strip_html(text)
    scale = _detect_scale(plain)

    summary = FilingSummary()

    # --- Company / filing metadata ---
    m = re.search(r"COMPANY\s+CONFORMED\s+NAME:\s+(.+)", plain)
    if m:
        summary.company_name = m.group(1).strip()

    m = re.search(r"FORM\s+TYPE:\s+(10-[KQ](?:/A)?)", plain, re.IGNORECASE)
    if m:
        summary.form_type = m.group(1).upper()

    m = re.search(r"PERIOD\s+OF\s+REPORT:\s+(\d{8}|\d{4}-\d{2}-\d{2})", plain)
    if m:
        summary.period_of_report = m.group(1)

    m = re.search(r"FILED\s+AS\s+OF\s+DATE:\s+(\d{8}|\d{4}-\d{2}-\d{2})", plain)
    if m:
        summary.filed_date = m.group(1)

    # --- Income Statement ---
    is_ = summary.income_statement
    is_.revenue        = _search_patterns(plain, _INCOME_PATTERNS["revenue"], scale)
    is_.gross_profit   = _search_patterns(plain, _INCOME_PATTERNS["gross_profit"], scale)
    is_.operating_income = _search_patterns(plain, _INCOME_PATTERNS["operating_income"], scale)
    is_.net_income     = _search_patterns(plain, _INCOME_PATTERNS["net_income"], scale)
    is_.eps_diluted    = _search_patterns(plain, _INCOME_PATTERNS["eps_diluted"])  # EPS not scaled

    # --- Balance Sheet ---
    bs = summary.balance_sheet
    bs.total_assets         = _search_patterns(plain, _BALANCE_PATTERNS["total_assets"], scale)
    bs.total_liabilities    = _search_patterns(plain, _BALANCE_PATTERNS["total_liabilities"], scale)
    bs.stockholders_equity  = _search_patterns(plain, _BALANCE_PATTERNS["stockholders_equity"], scale)
    bs.cash_and_equivalents = _search_patterns(plain, _BALANCE_PATTERNS["cash_and_equivalents"], scale)
    bs.current_assets       = _search_patterns(plain, _BALANCE_PATTERNS["current_assets"], scale)
    bs.current_liabilities  = _search_patterns(plain, _BALANCE_PATTERNS["current_liabilities"], scale)

    # Derived: total_debt (rough: total liabilities - current liabilities)
    if bs.total_liabilities and bs.current_liabilities:
        bs.total_debt = bs.total_liabilities - bs.current_liabilities

    # --- Cash Flow ---
    cf = summary.cash_flow
    cf.operating_cash_flow  = _search_patterns(plain, _CASHFLOW_PATTERNS["operating_cash_flow"], scale)
    cf.investing_cash_flow  = _search_patterns(plain, _CASHFLOW_PATTERNS["investing_cash_flow"], scale)
    cf.financing_cash_flow  = _search_patterns(plain, _CASHFLOW_PATTERNS["financing_cash_flow"], scale)
    cf.capital_expenditures = _search_patterns(plain, _CASHFLOW_PATTERNS["capital_expenditures"], scale)

    if cf.operating_cash_flow and cf.capital_expenditures:
        cf.free_cash_flow = cf.operating_cash_flow - abs(cf.capital_expenditures)

    # --- Narrative extraction ---
    summary.key_risks = _extract_sentences(
        plain,
        ["risk", "uncertainty", "competition", "regulatory", "litigation", "adverse"],
        max_sentences=6,
    )
    summary.business_highlights = _extract_sentences(
        plain,
        ["growth", "increase", "record", "launched", "acquired", "expand", "revenue grew"],
        max_sentences=5,
    )
    summary.mda_summary = _extract_sentences(
        plain,
        ["management", "discuss", "results of operations", "liquidity", "capital resources",
         "compared to", "increased by", "decreased by"],
        max_sentences=6,
    )

    return summary


# ---------------------------------------------------------------------------
# Calculated ratios
# ---------------------------------------------------------------------------

def compute_ratios(s: FilingSummary) -> dict[str, Optional[float]]:
    is_ = s.income_statement
    bs  = s.balance_sheet
    cf  = s.cash_flow

    def safe_div(a, b):
        if a is not None and b and b != 0:
            return round(a / b, 4)
        return None

    gross_margin = safe_div(is_.gross_profit, is_.revenue)
    operating_margin = safe_div(is_.operating_income, is_.revenue)
    net_margin = safe_div(is_.net_income, is_.revenue)
    current_ratio = safe_div(bs.current_assets, bs.current_liabilities)
    debt_to_equity = safe_div(bs.total_debt, bs.stockholders_equity)
    roa = safe_div(is_.net_income, bs.total_assets)
    roe = safe_div(is_.net_income, bs.stockholders_equity)
    fcf_yield = safe_div(cf.free_cash_flow, is_.revenue)

    return {
        "Gross Margin":        f"{gross_margin*100:.1f}%" if gross_margin is not None else None,
        "Operating Margin":    f"{operating_margin*100:.1f}%" if operating_margin is not None else None,
        "Net Profit Margin":   f"{net_margin*100:.1f}%" if net_margin is not None else None,
        "Current Ratio":       f"{current_ratio:.2f}" if current_ratio is not None else None,
        "Debt-to-Equity":      f"{debt_to_equity:.2f}" if debt_to_equity is not None else None,
        "Return on Assets":    f"{roa*100:.1f}%" if roa is not None else None,
        "Return on Equity":    f"{roe*100:.1f}%" if roe is not None else None,
        "FCF / Revenue":       f"{fcf_yield*100:.1f}%" if fcf_yield is not None else None,
    }


# ---------------------------------------------------------------------------
# Display / export
# ---------------------------------------------------------------------------

def _fmt(val: Optional[float], prefix: str = "$") -> str:
    if val is None:
        return "N/A"
    abs_val = abs(val)
    sign = "-" if val < 0 else ""
    if abs_val >= 1e9:
        return f"{sign}{prefix}{abs_val/1e9:.2f}B"
    if abs_val >= 1e6:
        return f"{sign}{prefix}{abs_val/1e6:.2f}M"
    if abs_val >= 1e3:
        return f"{sign}{prefix}{abs_val/1e3:.2f}K"
    return f"{sign}{prefix}{abs_val:.2f}"


def print_summary(s: FilingSummary, ratios: dict) -> None:
    sep = "=" * 64

    print(f"\n{sep}")
    print(f"  FINANCIAL FILING SUMMARY")
    print(sep)
    print(f"  Company       : {s.company_name or s.ticker or 'Unknown'}")
    print(f"  CIK           : {s.cik or 'N/A'}")
    print(f"  Form Type     : {s.form_type or 'N/A'}")
    print(f"  Period        : {s.period_of_report or 'N/A'}")
    print(f"  Filed         : {s.filed_date or 'N/A'}")

    print(f"\n{'─'*64}")
    print("  INCOME STATEMENT")
    print(f"{'─'*64}")
    is_ = s.income_statement
    print(f"  Revenue             : {_fmt(is_.revenue)}")
    print(f"  Gross Profit        : {_fmt(is_.gross_profit)}")
    print(f"  Operating Income    : {_fmt(is_.operating_income)}")
    print(f"  Net Income          : {_fmt(is_.net_income)}")
    print(f"  Diluted EPS         : {_fmt(is_.eps_diluted, prefix='$')}")

    print(f"\n{'─'*64}")
    print("  BALANCE SHEET")
    print(f"{'─'*64}")
    bs = s.balance_sheet
    print(f"  Total Assets        : {_fmt(bs.total_assets)}")
    print(f"  Current Assets      : {_fmt(bs.current_assets)}")
    print(f"  Current Liabilities : {_fmt(bs.current_liabilities)}")
    print(f"  Total Liabilities   : {_fmt(bs.total_liabilities)}")
    print(f"  Stockholders Equity : {_fmt(bs.stockholders_equity)}")
    print(f"  Cash & Equivalents  : {_fmt(bs.cash_and_equivalents)}")
    print(f"  Long-term Debt      : {_fmt(bs.total_debt)}")

    print(f"\n{'─'*64}")
    print("  CASH FLOW STATEMENT")
    print(f"{'─'*64}")
    cf = s.cash_flow
    print(f"  Operating CF        : {_fmt(cf.operating_cash_flow)}")
    print(f"  Investing CF        : {_fmt(cf.investing_cash_flow)}")
    print(f"  Financing CF        : {_fmt(cf.financing_cash_flow)}")
    print(f"  Capital Expenditures: {_fmt(cf.capital_expenditures)}")
    print(f"  Free Cash Flow      : {_fmt(cf.free_cash_flow)}")

    print(f"\n{'─'*64}")
    print("  KEY FINANCIAL RATIOS")
    print(f"{'─'*64}")
    for name, val in ratios.items():
        print(f"  {name:<22}: {val or 'N/A'}")

    if s.business_highlights:
        print(f"\n{'─'*64}")
        print("  BUSINESS HIGHLIGHTS")
        print(f"{'─'*64}")
        for i, h in enumerate(s.business_highlights, 1):
            # Word-wrap at 80 chars
            words = h.split()
            line, lines = "", []
            for w in words:
                if len(line) + len(w) + 1 > 76:
                    lines.append(line)
                    line = w
                else:
                    line = (line + " " + w).strip()
            if line:
                lines.append(line)
            print(f"  {i}. {lines[0]}")
            for l in lines[1:]:
                print(f"     {l}")

    if s.mda_summary:
        print(f"\n{'─'*64}")
        print("  MD&A HIGHLIGHTS")
        print(f"{'─'*64}")
        for i, h in enumerate(s.mda_summary, 1):
            words = h.split()
            line, lines = "", []
            for w in words:
                if len(line) + len(w) + 1 > 76:
                    lines.append(line)
                    line = w
                else:
                    line = (line + " " + w).strip()
            if line:
                lines.append(line)
            print(f"  {i}. {lines[0]}")
            for l in lines[1:]:
                print(f"     {l}")

    if s.key_risks:
        print(f"\n{'─'*64}")
        print("  KEY RISK FACTORS (sample)")
        print(f"{'─'*64}")
        for i, r in enumerate(s.key_risks[:4], 1):
            words = r.split()
            line, lines = "", []
            for w in words:
                if len(line) + len(w) + 1 > 76:
                    lines.append(line)
                    line = w
                else:
                    line = (line + " " + w).strip()
            if line:
                lines.append(line)
            print(f"  {i}. {lines[0]}")
            for l in lines[1:]:
                print(f"     {l}")

    print(f"\n{sep}\n")


def export_json(s: FilingSummary, ratios: dict, path: Path) -> None:
    def to_dict(obj):
        if hasattr(obj, "__dataclass_fields__"):
            return {k: to_dict(v) for k, v in obj.__dict__.items()}
        return obj

    output = {
        **to_dict(s),
        "ratios": ratios,
    }
    path.write_text(json.dumps(output, indent=2))
    print(f"JSON saved → {path}")


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Summarize 10-K / 10-Q SEC financial filings.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  # Fetch latest 10-K for Apple (email required by SEC):
  python financial_summarizer.py --ticker AAPL --email you@example.com

  # Or set once via environment variable (Windows PowerShell):
  $env:EDGAR_EMAIL="you@example.com"
  python financial_summarizer.py --ticker AAPL

  # Fetch latest 10-Q:
  python financial_summarizer.py --ticker MSFT --form 10-Q --email you@example.com

  # Parse a locally saved filing file (no email needed):
  python financial_summarizer.py --file ./apple_10k.htm

  # Save output as JSON:
  python financial_summarizer.py --ticker TSLA --email you@example.com --json output.json
""",
    )
    src = p.add_mutually_exclusive_group(required=True)
    src.add_argument("--ticker", metavar="SYMBOL",
                     help="Stock ticker (e.g. AAPL). Fetches from SEC EDGAR.")
    src.add_argument("--cik", metavar="CIK",
                     help="SEC CIK number (10-digit, zero-padded).")
    src.add_argument("--file", metavar="PATH",
                     help="Path to a local 10-K/10-Q filing (HTML or text).")
    p.add_argument("--form", choices=["10-K", "10-Q"], default="10-K",
                   help="Form type when fetching from EDGAR (default: 10-K).")
    p.add_argument("--json", metavar="PATH",
                   help="Export structured data to a JSON file.")
    p.add_argument("--no-print", action="store_true",
                   help="Suppress console output (useful with --json).")
    p.add_argument(
        "--email", metavar="EMAIL", default="",
        help=(
            "Your email address for the SEC EDGAR User-Agent header (required "
            "by SEC fair-access policy). Can also be set via the EDGAR_EMAIL "
            "environment variable. Example: --email you@example.com"
        ),
    )
    return p


def main() -> None:
    import os
    parser = build_parser()
    args = parser.parse_args()

    # Resolve contact email: CLI flag > env var > placeholder
    global _CONTACT_EMAIL
    _CONTACT_EMAIL = args.email or os.environ.get("EDGAR_EMAIL", "")
    if not _CONTACT_EMAIL and not args.file:
        print(
            "Tip: provide your email via --email you@example.com (or set the\n"
            "     EDGAR_EMAIL env var) to comply with SEC EDGAR's access policy.\n"
            "     Using placeholder — requests may be throttled or blocked.\n"
        )

    text = ""
    summary = FilingSummary()

    if args.file:
        # ---- Local file mode ----
        file_path = Path(args.file)
        if not file_path.exists():
            print(f"Error: file not found: {args.file}", file=sys.stderr)
            sys.exit(1)
        print(f"Reading local file: {file_path}")
        text = file_path.read_text(errors="replace")
        summary = parse_financials(text)

    else:
        # ---- SEC EDGAR mode ----
        cik = args.cik
        if args.ticker:
            try:
                cik = lookup_cik(args.ticker)
                summary.ticker = args.ticker.upper()
            except ValueError as e:
                print(f"Error: {e}", file=sys.stderr)
                sys.exit(1)
            except (URLError, HTTPError) as e:
                print(f"Network error: {e}", file=sys.stderr)
                sys.exit(1)

        summary.cik = cik
        print(f"CIK: {cik}  |  Fetching {args.form} filings...")

        try:
            filings = get_filings(cik, form_type=args.form, count=1)
        except Exception as e:
            print(f"Error fetching filings: {e}", file=sys.stderr)
            sys.exit(1)

        if not filings:
            print(f"No {args.form} filings found for CIK {cik}.", file=sys.stderr)
            sys.exit(1)

        filing = filings[0]
        summary.company_name  = filing["company"]
        summary.form_type     = filing["form"]
        summary.filed_date    = filing["filed"]
        summary.period_of_report = filing["period"]

        print(f"Found: {filing['form']} filed {filing['filed']}  (period {filing['period']})")
        print(f"Downloading filing document...")

        try:
            text = fetch_filing_text(cik, filing["accession"])
        except Exception as e:
            print(f"Warning: could not download full document ({e}). Partial data only.")
            text = ""

        if text:
            parsed = parse_financials(text)
            # Merge: keep metadata from EDGAR, take financials from parsed doc
            summary.income_statement  = parsed.income_statement
            summary.balance_sheet     = parsed.balance_sheet
            summary.cash_flow         = parsed.cash_flow
            summary.key_risks         = parsed.key_risks
            summary.business_highlights = parsed.business_highlights
            summary.mda_summary       = parsed.mda_summary

    ratios = compute_ratios(summary)

    if not args.no_print:
        print_summary(summary, ratios)

    if args.json:
        export_json(summary, ratios, Path(args.json))


if __name__ == "__main__":
    main()
