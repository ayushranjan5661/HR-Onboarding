"""AI hiring report (agent AG-05) as a branded PDF for download.

Built from a saved report (the same JSON the dashboard shows), drawn with
PyMuPDF on the shared reference_pdf page helpers: LevelShift logo banner,
page breaks that keep headings with their text, numbered confidential footer.
"""
from datetime import datetime, timedelta, timezone
from typing import Optional

import pymupdf

from app.services.reference_pdf import (_BOLD, _INK, _ITAL, _LEFT, _LH, _LOGO_ASPECT, _LOGO_W,
                                        _MUTED, _REG, _RIGHT, _Report, _draw_logo, _rgb, _wrap)

_IST = timezone(timedelta(hours=5, minutes=30))   # the hiring team's time zone
_NAVY, _PANEL, _ACCENT = "#312e81", "#4338ca", "#f59e0b"
_SUMMARY = ("#4f46e5", "#eef2ff")
_ACTIONS = "#0d9488"
_SECTION = "#7c3aed"
_WARN = ("#b45309", "#fffbeb")
_PRIORITY = {"high": "#dc2626", "medium": "#d97706", "low": "#16a34a"}
_CONFIDENCE = {"high": "#16a34a", "medium": "#d97706", "low": "#dc2626"}
_BY_TEXT = {"llm": "Written by AI", "rules": "Written by fixed rules (AI not used)",
            "paused": "Written by fixed rules (AI paused)"}

# The built-in PDF fonts cover Latin-1 only: swap the few other characters
# the report text uses so nothing prints as "?".
_SWAP = str.maketrans({"₹": "Rs ", "→": "->", "←": "<-", "–": "-", "—": " - ", "‘": "'", "’": "'",
                       "“": '"', "”": '"', "…": "...", "•": "-", "≥": ">=", "≤": "<=", "≈": "~",
                       "×": "x", " ": " ", " ": " ", " ": " "})


def _t(value) -> str:
    s = "" if value is None else str(value)
    s = s.translate(_SWAP)
    return s.encode("latin-1", "replace").decode("latin-1")


def _period(days: int) -> str:
    return f"Last {days} days" if days else "All time"


def _when(dt) -> str:
    if not dt:
        return ""
    if isinstance(dt, str):
        try:
            dt = datetime.fromisoformat(dt)
        except ValueError:
            return dt
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(_IST).strftime("%d/%m/%Y, %I:%M %p") + " IST"


class _HiringPdf(_Report):
    def __init__(self) -> None:
        super().__init__(title="AI Hiring Report")

    def para(self, text: str, font=_REG, size=10.0, color=_INK, indent=0.0, after=4.0) -> None:
        """Wrapped text that may run across pages line by line."""
        lh = size * _LH
        for ln in _wrap(_t(text), font, size, _RIGHT - _LEFT - indent):
            self._ensure(lh)
            self._text(_LEFT + indent, self.y + size, ln, font, size, color)
            self.y += lh
        self.y += after

    def bullets(self, items, color: str, numbered: bool = False) -> None:
        size, lh = 10.0, 10.0 * _LH
        for i, item in enumerate(items or []):
            lines = _wrap(_t(item), _REG, size, _RIGHT - _LEFT - 22)
            self._ensure(lh * min(2, len(lines)))
            mark = f"{i + 1}." if numbered else "-"
            self._text(_LEFT + 6, self.y + size, mark, _BOLD, size, color)
            for ln in lines:
                self._ensure(lh)
                self._text(_LEFT + 22, self.y + size, ln, _REG, size, _INK)
                self.y += lh
            self.y += 3

    def pill(self, x: float, y: float, text: str, color: str) -> float:
        """A small rounded label; returns its width."""
        text = _t(text).upper()
        w = pymupdf.get_text_length(text, _BOLD, 7) + 12
        self.page.draw_rect(pymupdf.Rect(x, y, x + w, y + 13), color=None, fill=_rgb(color), radius=0.4)
        self._text(x + 6, y + 9.4, text, _BOLD, 7, "#ffffff")
        return w

    def header(self, r: dict) -> None:
        box = pymupdf.Rect(_LEFT, self.y, _RIGHT, self.y + 74)
        self.page.draw_rect(box, color=None, fill=_rgb(_NAVY), radius=0.12)
        self.page.draw_rect(pymupdf.Rect(_RIGHT - 150, box.y0, _RIGHT, box.y1), color=None,
                            fill=_rgb(_PANEL), radius=0.12)
        self._text(box.x0 + 18, box.y0 + 31, self.title, _BOLD, 20, "#ffffff")
        self._text(box.x0 + 18, box.y0 + 51, f"Onboarding data, {_period(r.get('period_days') or 0).lower()}",
                   _REG, 10, "#c7d2fe")
        _draw_logo(self.page, pymupdf.Rect(_RIGHT - 16 - _LOGO_W, box.y0 + 20,
                                           _RIGHT - 16, box.y0 + 20 + _LOGO_W / _LOGO_ASPECT))
        stamp = f"Report of {_when(r.get('created_at'))}"
        w = pymupdf.get_text_length(stamp, _REG, 8)
        self._text(_RIGHT - 16 - w, box.y0 + 51, stamp, _REG, 8, "#c7d2fe")
        self.page.draw_rect(pymupdf.Rect(_LEFT, box.y1 + 4, _RIGHT, box.y1 + 8), color=None,
                            fill=_rgb(_ACCENT), radius=0.5)
        self.y = box.y1 + 20

        # Meta line: who / how / how sure.
        conf = (r.get("report") or {}).get("confidence") or {}
        level = (conf.get("level") or "").lower()
        meta = "  ·  ".join(x for x in (
            _BY_TEXT.get(r.get("generated_by"), r.get("generated_by") or ""),
            f"Requested by {r['created_by']}" if r.get("created_by") else "",
            f"Model {r['model']}" if r.get("model") and r.get("generated_by") == "llm" else "") if x)
        x = _LEFT
        if level:
            x += self.pill(x, self.y, f"{level} confidence", _CONFIDENCE.get(level, _MUTED)) + 8
        self._text(x, self.y + 9.4, _t(meta), _REG, 8.5, _MUTED)
        self.y += 24


def build(r: dict) -> bytes:
    """r: the saved report as GET /admin/dashboard/ai-reports/{id} returns it."""
    rep = r.get("report") or {}
    titles = r.get("section_titles") or {}
    pdf = _HiringPdf()
    pdf.header(r)

    pdf.para(rep.get("headline") or "AI hiring report", _BOLD, 15, "#111827", after=10)

    if rep.get("summary"):
        pdf.section("In short", _SUMMARY[0], keep_with=40)
        pdf.gap(6)
        pdf.bullets(rep["summary"], _SUMMARY[0])
        pdf.gap(8)

    actions = rep.get("actions") or []
    if actions:
        pdf.section("What to do next", _ACTIONS, keep_with=40)
        pdf.gap(6)
        for i, a in enumerate(actions):
            pr = (a.get("priority") or "").lower()
            lines = _wrap(_t(a.get("action")), _BOLD, 10, _RIGHT - _LEFT - 84)
            pdf._ensure(16 + 13 * len(lines))
            pdf._text(_LEFT + 4, pdf.y + 10, f"{i + 1}.", _BOLD, 10, _ACTIONS)
            if pr:
                pdf.pill(_LEFT + 22, pdf.y + 0.5, pr, _PRIORITY.get(pr, _MUTED))
            for ln in lines:
                pdf._ensure(13.5)
                pdf._text(_LEFT + 84, pdf.y + 10, ln, _BOLD, 10, _INK)
                pdf.y += 13.5
            if a.get("why"):
                pdf.para(a["why"], _REG, 9, _MUTED, indent=84, after=0)
            pdf.y += 6
        pdf.gap(6)

    for key, sec in (rep.get("sections") or {}).items():
        pdf.subheading(_t(titles.get(key) or key.replace("_", " ").title()), _SECTION)
        if sec.get("verdict"):
            pdf.para(sec["verdict"], _BOLD, 10, _INK, after=4)
        pdf.bullets(sec.get("points"), _SECTION)
        pdf.gap(4)

    # Trust notes, then the standing caveat.
    pdf.subheading("About this report", _MUTED)
    conf = rep.get("confidence") or {}
    if conf.get("reason"):
        pdf.para(f"How much to trust this: {conf['reason']}", _REG, 9, _INK)
    if r.get("note"):
        pdf.para(r["note"], _REG, 9, _INK)
    untraced = r.get("untraced_numbers") or []
    if untraced:
        pdf.note(_t("Check before acting: these figures could not be traced to the data: "
                    + ", ".join(str(u) for u in untraced) + "."), *_WARN)
        pdf.gap(6)
    pdf.para('Groups with fewer than 3 candidates show counts only. "All forms filled" means the '
             "candidate completed every form. Advice is a starting point for a decision, not the "
             "decision. Built from group totals only: no names or contact details.",
             _ITAL, 8.5, _MUTED)
    return pdf.finish()


def filename(r: dict) -> str:
    created: Optional[datetime] = r.get("created_at")
    day = created.strftime("%Y-%m-%d") if isinstance(created, datetime) else "report"
    period = f"{r.get('period_days')}d" if r.get("period_days") else "all-time"
    return f"LevelShift_AI_Hiring_Report_{day}_{period}.pdf"
