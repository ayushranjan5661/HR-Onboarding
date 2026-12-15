"""Read the engagement terms off a consultant's SOW (LevelShift "Exhibit A"
template, Full Time and On-Demand variants) for the Zoho Consultant Tracker.

No LLM: PDF text layer (rebuilt into table rows from word positions, because
PyMuPDF's plain text lists the label column before the value column), .docx
paragraphs, or local OCR for scans via app/agents/doc_validator.extract.
Everything is optional: a field the SOW does not state is simply absent.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, datetime

# Row labels of the Engagement Information table. Any of them ends the
# value of the label before it (scope bullets, wrapped notice text).
_LABELS = {
    "start_date": r"start\s*date",
    "end_date": r"end\s*date",
    "service_type": r"service\s*type",
    "consultant_name": r"consultant\s*name",
    "reporting_manager": r"reporting\s*manager",
    "scope": r"scope\s*of\s*(?:services?|work)",
    "schedule": r"project\s*schedule",
    "pricing": r"pricing\s*(?:and|&)\s*rates?",
    "location": r"location",
    "payment_terms": r"payment\s*terms",
    "invoice_to": r"invoice\s*to",
    "notice": r"notice\s*period",
}
_LABEL_RE = {k: re.compile(rf"^\s*{v}\b\s*:?\s*", re.I) for k, v in _LABELS.items()}
# The table ends at the bullet list below it / the acknowledgment block.
_END_RE = re.compile(r"^\s*(?:[•●▪\-*]\s*)?(?:taxes\s+will|acknowledg|please\s+sign)", re.I)
# Any leading glyph that is not a letter, digit or bracket ("•", "\uf0b7", "\ufffd"...).
_BULLET_RE = re.compile(r"^\s*[^\w\s(\[]+\s*")
_NUMBER_WORDS = {"seven": 7, "fifteen": 15, "thirty": 30, "forty five": 45, "forty-five": 45,
                 "sixty": 60, "ninety": 90}


@dataclass
class SowTerms:
    start_date: date | None = None
    end_date: date | None = None
    reporting_manager: str = ""
    notice_days: int | None = None
    cost: str = ""                 # digits, e.g. "120000"
    cost_unit: str = ""            # "month" | "hour" | ""
    scopes: list[str] = field(default_factory=list)
    schedule: str = ""             # Project Schedule, e.g. "9.00am to 6.00pm (Monday to Friday)"

    def found(self) -> list[str]:
        return [k for k in ("start_date", "end_date", "reporting_manager", "notice_days",
                            "cost", "scopes", "schedule") if getattr(self, k)]


# ---------------------------------------------------------------------------
# Text
# ---------------------------------------------------------------------------
def _pdf_lines(data: bytes) -> list[str]:
    """Visual lines of a PDF: words grouped by baseline, left to right, so a
    table row reads "Start Date: 01/12/2026"."""
    import pymupdf
    lines: list[str] = []
    with pymupdf.open(stream=data, filetype="pdf") as pdf:
        for page in pdf:
            words = sorted(page.get_text("words"), key=lambda w: (round(w[3], 1), w[0]))
            rows: list[list] = []
            for w in words:
                if rows and abs(rows[-1][0] - w[3]) <= 3:
                    rows[-1][1].append(w)
                else:
                    rows.append([w[3], [w]])
            for _, row in rows:
                lines.append(" ".join(w[4] for w in sorted(row, key=lambda w: w[0])))
    return lines


def text_lines(data: bytes, content_type: str | None, filename: str) -> list[str]:
    from app.agents import doc_validator
    if data[:5] == b"%PDF-":
        lines = _pdf_lines(data)
        if len(" ".join(lines).split()) >= 30:      # a real text layer
            return lines
    elif data[:4] == b"PK\x03\x04" or (filename or "").lower().endswith(".docx"):
        text = doc_validator.docx_text(data, limit=200000)
        if text.strip():
            return text.splitlines()
    return doc_validator.extract(data, content_type, filename).text.splitlines()


# ---------------------------------------------------------------------------
# Parsing
# ---------------------------------------------------------------------------
def _which_label(line: str) -> tuple[str, str] | None:
    for key, rx in _LABEL_RE.items():
        m = rx.match(line)
        if m:
            return key, line[m.end():].strip()
    return None


def _sections(lines: list[str]) -> dict[str, list[str]]:
    """{label key: [value lines]} from the first table occurrence of each
    label. The value is the rest of the label's line plus the following
    lines up to the next label."""
    out: dict[str, list[str]] = {}
    current = None
    for raw in lines:
        line = raw.strip()
        if not line:
            continue
        if _END_RE.match(line):
            current = None
            continue
        hit = _which_label(line)
        if hit:
            key, rest = hit
            if key in out:            # second occurrence (e.g. footer): stop collecting
                current = None
                continue
            current = key
            out[key] = [rest] if rest else []
        elif current:
            out[current].append(line)
    return out


_MONTHS = "jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec"
_DATE_RES = [
    (re.compile(r"\b(\d{1,2})[/.\-](\d{1,2})[/.\-](\d{4})\b"), "dmy"),
    (re.compile(rf"\b(\d{{1,2}})(?:st|nd|rd|th)?[\s\-/]*([a-z]+)[\s\-/,]*(\d{{4}})\b", re.I), "dMy"),
    (re.compile(r"\b(\d{4})-(\d{1,2})-(\d{1,2})\b"), "ymd"),
]


def parse_date(text: str) -> date | None:
    for rx, kind in _DATE_RES:
        for m in rx.finditer(text or ""):
            try:
                if kind == "dmy":
                    return date(int(m[3]), int(m[2]), int(m[1]))
                if kind == "ymd":
                    return date(int(m[1]), int(m[2]), int(m[3]))
                month = m[2].lower()
                if not re.match(rf"^(?:{_MONTHS})", month):
                    continue
                return datetime.strptime(f"{m[1]} {month[:3]} {m[3]}", "%d %b %Y").date()
            except ValueError:
                continue
    return None


def parse_notice_days(text: str) -> int | None:
    text = re.sub(r"\s+", " ", text or "").lower()
    m = re.search(r"\(?(\d{1,3})\)?\s*(?:calendar\s+|working\s+)?days", text)
    if m:
        return int(m[1])
    m = re.search(r"\(?(\d{1,2})\)?\s*months?", text)
    if m:
        return int(m[1]) * 30
    for word, n in _NUMBER_WORDS.items():
        if re.search(rf"\b{word}\b\s*days", text):
            return n
    return None


def parse_cost(text: str) -> str:
    m = re.search(r"(?:INR|Rs\.?|₹)\s*([\d,]+(?:\.\d+)?)", text or "", re.I)
    if not m:
        m = re.search(r"\b(\d{1,3}(?:,\d{2,3})+|\d{3,})(?:\.\d+)?\b", text or "")
    if not m:
        return ""
    value = m[1].replace(",", "")
    if "." in value:
        value = value.rstrip("0").rstrip(".")
    return value


def _scope_items(lines: list[str]) -> list[str]:
    items: list[str] = []
    for line in lines:
        bullet = bool(_BULLET_RE.match(line))
        text = _BULLET_RE.sub("", line).strip()
        if not text:
            continue
        if items and not bullet and not items[-1].endswith((".", ";", ":")):
            items[-1] = f"{items[-1]} {text}"     # wrapped bullet
        else:
            items.append(text)
    return items


def parse_schedule(lines: list[str]) -> str:
    """Project Schedule as one line. The On-Demand row splits its label
    ("Not to exceed / hours per month") around the number: rebuilt as
    "Not to exceed 60 hours per month"."""
    text = re.sub(r"\s+", " ", " ".join(lines)).strip(" .,:;")
    low = text.lower()
    if "not to exceed" in low and "hour" in low:
        m = re.search(r"\b(\d{1,3})\b", text)
        if not m:
            return ""
        unit = next((u for u in ("day", "week", "month") if f"per {u}" in low), "month")
        return f"Not to exceed {m[1]} hours per {unit}"
    return text


def _clean_name(text: str) -> str:
    return re.sub(r"\s+", " ", text or "").strip(" .,:;-")


def parse(lines: list[str]) -> SowTerms:
    sec = _sections(lines)
    terms = SowTerms()
    joined = {k: " ".join(v) for k, v in sec.items()}
    terms.start_date = parse_date(joined.get("start_date", ""))
    terms.end_date = parse_date(joined.get("end_date", ""))
    terms.reporting_manager = _clean_name((sec.get("reporting_manager") or [""])[0])
    terms.notice_days = parse_notice_days(joined.get("notice", ""))
    pricing = sec.get("pricing") or []
    # The label itself says the unit: "INR Per Month" / "INR Per Hour".
    label_text = joined.get("pricing", "").lower()
    terms.cost_unit = ("hour" if "per hour" in label_text or "hourly" in label_text
                       else "month" if "per month" in label_text or "monthly" in label_text
                       else "")
    terms.cost = parse_cost(" ".join(pricing))
    terms.scopes = _scope_items(sec.get("scope") or [])
    terms.schedule = parse_schedule(sec.get("schedule") or [])
    return terms


def extract(data: bytes, content_type: str | None = None, filename: str = "") -> SowTerms:
    return parse(text_lines(data, content_type, filename))


# ---------------------------------------------------------------------------
# Zoho helpers
# ---------------------------------------------------------------------------
SCOPE_LIMIT = 255     # each of Zoho's three Scope of work fields


def pack_scopes(items: list[str], slots: int = 3, limit: int = SCOPE_LIMIT) -> list[str]:
    """Spread scope bullets over `slots` text fields of `limit` chars: one
    item per field while they fit, then the remaining items joined into the
    last field; anything over the limit is cut with an ellipsis."""
    items = [i.strip() for i in items if i and i.strip()]
    if not items:
        return []
    if len(items) <= slots:
        packed = items
    else:
        rest = items[slots - 1:]
        packed = items[:slots - 1] + [" ".join(i if i.endswith((".", ";")) else i + ";"
                                              for i in rest).rstrip(";")]
    return [p if len(p) <= limit else p[:limit - 1].rstrip() + "…" for p in packed]
