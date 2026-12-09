"""
INDUCTA-AG-05 Hiring Report: a plain-English hiring report for the Master Admin.

The dashboard shows charts; this agent turns the same data into sentences a
decision-maker can act on without reading a chart: how many were invited and
how many filled every form, which kind of candidate to target (fresher,
experienced, consultant), when and where to hire, where the process is slow,
what candidates ask for (salary, notice), and what to do next.

Three layers, each usable on its own:

  1. FACTS     build_facts(): group totals only, computed in Python. No name,
               email, phone or single-candidate value ever leaves here. Any
               group smaller than MIN_GROUP keeps its count but loses its
               rates and medians, so no one person's salary can be read off.
  2. FINDINGS  rule_report(): deterministic best / worst / bottleneck calls
               and templated sentences. This is the whole report when the
               model is off, paused or fails, and it grounds the model.
  3. MODEL     _llm_write(): Azure OpenAI rewrites the findings as a report,
               using only numbers in the facts. Its output is type-checked,
               gaps are filled from layer 2, and any figure that cannot be
               traced back to the facts is listed under the report.

Advisory only: it changes no record and decides nothing about a candidate.
"""
from __future__ import annotations

import json
import re
import urllib.error
import urllib.request
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from statistics import median

from app.config import settings
from app.models import CandidateStage, CandidateType, FormStatus, FormType

MIN_GROUP = 3            # smaller groups: count only, no rates or medians
TOP = 8                  # most places / sources / positions listed
SECTIONS = {
    "overview": "Invited vs all forms filled",
    "who": "Which candidates to target",
    "when": "When to hire",
    "where": "Where to hire from",
    "process": "Hiring process health",
    "salary": "Salary and notice period",
}
_PRIORITIES = ("high", "medium", "low")
_STEP_NAMES = ["were invited", "filled their first form", "were approved by HR",
               "sent their documents", "filled all forms"]
_EXP_BANDS = [(0, 2, "0-2 years"), (2, 5, "2-5 years"), (5, 10, "5-10 years"),
              (10, 99, "10+ years")]


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------

def _number(text) -> float | None:
    """First number in a free-text answer ('12.5 LPA', '60 days', '3+')."""
    if text is None:
        return None
    m = re.search(r"\d+(?:\.\d+)?", str(text).replace(",", ""))
    return float(m.group(0)) if m else None


def _med(values, digits=1):
    values = [v for v in values if v is not None]
    return round(median(values), digits) if values else None


def _pct(part, whole):
    return round(100 * part / whole, 1) if whole else None


def _fmt(v, unit=""):
    if v is None:
        return "not known"
    v = int(v) if float(v).is_integer() else v
    return f"{v}{unit}"


def _days_text(d) -> str:
    """0.1 -> 'about 2 hours', 3.04 -> '3 days'."""
    if d is None:
        return "not known"
    if d < 1:
        h = max(1, round(d * 24))
        return f"about {h} hour{'s' if h != 1 else ''}"
    return f"{_fmt(round(d, 1))} days"


def _period_in(days: int) -> str:
    return "so far" if not days else f"in {_period_label(days)}"


def _period_label(days: int) -> str:
    return {0: "all time", 30: "the last 30 days", 60: "the last 60 days", 90: "the last 90 days",
            180: "the last 6 months", 365: "the last 12 months"}.get(days, f"the last {days} days")


def _step_reached(c, dash) -> int:
    """Furthest funnel step (0-4) a candidate reached; same rules as the dashboard funnel."""
    if c.stage == CandidateStage.ONBOARDING_COMPLETE:
        return 4
    subs = {s.form_type: s for s in c.submissions}
    first = subs.get(dash._first_form(c))
    approved_stages = (CandidateStage.APPROVED_FOR_BGV, CandidateStage.ONBOARDING_COMPLETE)
    filled = bool(first and first.submitted_at) or c.stage in (
        CandidateStage.CIF_SUBMITTED, *approved_stages)
    approved = c.stage in approved_stages or bool(first and first.status == FormStatus.APPROVED)
    docs = subs.get(FormType.DOCUMENT_COLLECTION)
    docs_in = approved and (not c.fills_cif or bool(docs and docs.submitted_at))
    return 3 if filled and approved and docs_in else 2 if filled and approved else 1 if filled else 0


def _segment(label: str, cands: list, dash) -> dict:
    """Totals for one group. Rates and medians only when the group is big enough."""
    filled = [c for c in cands if c.stage == CandidateStage.ONBOARDING_COMPLETE]
    rejected = sum(c.stage == CandidateStage.REJECTED for c in cands)
    out = {"group": label, "invited": len(cands), "all_forms_filled": len(filled),
           "rejected": rejected, "in_progress": len(cands) - len(filled) - rejected}
    if len(cands) < MIN_GROUP:
        out["too_few_to_judge"] = True
        return out
    decided = len(filled) + rejected
    stuck_at = [_step_reached(c, dash) for c in cands
                if c.stage not in (CandidateStage.ONBOARDING_COMPLETE, CandidateStage.REJECTED)]
    cif = [c.cif_details for c in cands if c.cif_details]
    current = [_number(d.current_ctc_lpa) for d in cif]
    expected = [_number(d.expected_ctc_lpa) for d in cif]
    hikes = [100 * (e - cu) / cu for cu, e in zip(current, expected) if cu and e and cu > 0]
    out.update({
        "completion_rate_pct": _pct(len(filled), len(cands)),
        "success_rate_pct": _pct(len(filled), decided),
        "median_days_to_all_forms": _med(dash._days(c.created_at, dash._completed_at(c)) for c in filled),
        "most_common_stop": (_STEP_NAMES[max(set(stuck_at), key=stuck_at.count)]
                             if stuck_at else None),
    })
    # Salary / notice only from CIF answers, and only for groups big enough.
    with_ctc = [v for v in expected if v is not None]
    if len(with_ctc) >= MIN_GROUP:
        out["median_current_ctc_lpa"] = _med(current)
        out["median_expected_ctc_lpa"] = _med(expected)
        out["median_hike_asked_pct"] = _med(hikes, 0)
    notice = [_number(d.notice_period_days) for d in cif]
    if len([n for n in notice if n is not None]) >= MIN_GROUP:
        out["median_notice_days"] = _med(notice, 0)
    exp = [_number(d.total_experience_yrs) for d in cif]
    if len([e for e in exp if e is not None]) >= MIN_GROUP:
        out["median_experience_yrs"] = _med(exp)
    return out


def _segments(groups: dict, dash, top=None) -> list[dict]:
    rows = [_segment(k, v, dash) for k, v in groups.items()]
    rows.sort(key=lambda r: -r["invited"])
    return rows[:top] if top else rows


# ---------------------------------------------------------------------------
# 1. Facts: group totals only
# ---------------------------------------------------------------------------

def build_facts(db, days: int) -> dict:
    from app import dashboard_geo
    from app.routers import dashboard as dash

    now = datetime.now(timezone.utc)
    start = now - timedelta(days=days) if days else None
    everyone = dash._load(db)
    cohort = [c for c in everyone if dash._in(c.created_at, start, now)]
    first_invite = min((dash._aware(c.created_at) for c in everyone if c.created_at), default=None)
    history_months = (round((now - first_invite).days / 30.4, 1) if first_invite else 0)

    by_type, by_band, by_state, by_city, by_source, by_position = (defaultdict(list) for _ in range(6))
    for c in cohort:
        by_type[dash._type_label(c)].append(c)
        d = c.cif_details
        if c.candidate_type == CandidateType.EXPERIENCED and d:
            yrs = _number(d.total_experience_yrs)
            if yrs is not None:
                band = next((b for lo, hi, b in _EXP_BANDS if lo <= yrs < hi), "10+ years")
                by_band[band].append(c)
        city, state = dashboard_geo.locate(c)
        if state:
            by_state[state].append(c)
        if city:
            by_city[city].append(c)
        if c.fills_cif and d and d.source:
            by_source[d.source.strip()].append(c)
            if d and d.position_applied_for:
                by_position[d.position_applied_for.strip().title()].append(c)

    # Months use every candidate ever invited: one period is too short to show a season.
    by_month = defaultdict(list)
    for c in everyone:
        at = dash._aware(c.created_at)
        if at:
            by_month[at.strftime("%Y-%m")].append(c)
    months = []
    for key in sorted(by_month):
        row = _segment(datetime.strptime(key, "%Y-%m").strftime("%B %Y"), by_month[key], dash)
        row.pop("most_common_stop", None)
        months.append(row)

    overview = _segment("All candidates", cohort, dash)
    filled_in_period = [c for c in everyone if dash._in(dash._completed_at(c), start, now)]
    prev = None
    if days:
        p_start = start - timedelta(days=days)
        prev = {"invited": sum(dash._in(c.created_at, p_start, start) for c in everyone),
                "all_forms_filled": sum(dash._in(dash._completed_at(c), p_start, start)
                                        for c in everyone)}

    pipeline = [c for c in everyone if c.stage in dash.PIPELINE]
    review_waits = [dash._days(s.submitted_at, now) for c in pipeline for s in c.visible_submissions
                    if s.status in dash.WAITING_REVIEW]
    turnaround = []
    for t in dash._turnaround(everyone, start, now):
        reviewed = t["approved"] + t["rejected"]
        turnaround.append({
            "form": t["label"], "sent": t["sent"], "submitted": t["submitted"],
            "approved": t["approved"], "sent_back": t["rejected"],
            "sent_back_pct": _pct(t["rejected"], reviewed) if reviewed >= MIN_GROUP else None,
            "median_days_candidate_takes": t["median_fill_days"] if t["fill_samples"] >= MIN_GROUP else None,
            "median_days_hr_takes": t["median_review_days"] if t["review_samples"] >= MIN_GROUP else None,
            "open_with_candidates_now": t["open_now"], "awaiting_hr_now": t["awaiting_review_now"],
        })

    return {
        "period": {"label": _period_label(days), "days": days,
                   "from": start.date().isoformat() if start else
                   (first_invite.date().isoformat() if first_invite else None),
                   "to": now.date().isoformat(),
                   "history_months": history_months,
                   "first_invite": first_invite.date().isoformat() if first_invite else None},
        "rules": {"min_group_size": MIN_GROUP,
                  "completion_rate": "all forms filled / invited, for candidates invited in the period",
                  "success_rate": "all forms filled / (all forms filled + rejected)"},
        "overview": {**overview,
                     "all_forms_filled_during_period": len(filled_in_period),
                     "median_days_to_all_forms_during_period": _med(
                         dash._days(c.created_at, dash._completed_at(c)) for c in filled_in_period),
                     "previous_period": prev},
        "funnel": [{"step": f["label"], "count": f["count"], "pct_of_invited": f["pct_of_invited"]}
                   for f in dash._funnel(cohort)],
        "by_category": _segments(by_type, dash),
        "experienced_by_years": _segments(by_band, dash),
        "by_invite_month_all_time": months,
        "by_state": _segments(by_state, dash, TOP),
        "location_not_given": sum(1 for c in cohort if not any(dashboard_geo.locate(c))),
        "source_not_given": sum(1 for c in cohort if c.fills_cif
                                and not (c.cif_details and c.cif_details.source)),
        "by_city": _segments(by_city, dash, TOP),
        "by_source": _segments(by_source, dash, TOP),
        "by_position": _segments(by_position, dash, TOP),
        "process": {
            "forms": turnaround,
            "in_progress_now": len(pipeline),
            "awaiting_hr_review_now": len(review_waits),
            "overdue_hr_reviews": sum(1 for d in review_waits
                                      if d is not None and d > dash.REVIEW_SLA_DAYS),
            "hr_review_target_days": dash.REVIEW_SLA_DAYS,
            "idle_over_7_days": sum(1 for c in pipeline
                                    if (dash._days(dash._last_activity(c), now) or 0) > dash.STUCK_DAYS),
        },
    }


# ---------------------------------------------------------------------------
# 2. Findings: deterministic report (the no-AI path)
# ---------------------------------------------------------------------------

def _judged(rows):
    return [r for r in rows if not r.get("too_few_to_judge") and r["group"] not in
            ("Not given", "Not given yet")]


def _best(rows, key="completion_rate_pct"):
    rows = [r for r in _judged(rows) if r.get(key) is not None]
    return max(rows, key=lambda r: (r[key], r["invited"])) if rows else None


def _worst(rows, key="completion_rate_pct"):
    rows = [r for r in _judged(rows) if r.get(key) is not None]
    return min(rows, key=lambda r: (r[key], -r["invited"])) if len(rows) > 1 else None


LEAD_POINTS = 10        # a lead smaller than this (percentage points) is not a clear winner


def _lead_verdict(rows, best, template: str, none_text: str) -> str:
    if not best:
        return none_text
    others = [r["completion_rate_pct"] for r in _judged(rows)
              if r is not best and r.get("completion_rate_pct") is not None]
    runner = max(others, default=None)
    if runner is not None and best["completion_rate_pct"] - runner < LEAD_POINTS:
        return (f"No group clearly stands out yet: {best['group']} leads narrowly "
                f"({_fmt(best['completion_rate_pct'], '%')} vs {_fmt(runner, '%')}).")
    return template.format(g=best["group"])


def _section(verdict: str, points: list[str]) -> dict:
    return {"verdict": verdict, "points": [p for p in points if p]}


def rule_report(f: dict) -> dict:
    o, period = f["overview"], f["period"]["label"]
    period_in = _period_in(f["period"]["days"])
    cats, months = f["by_category"], f["by_invite_month_all_time"]
    states, sources = f["by_state"], f["by_source"]
    proc = f["process"]
    actions = []

    # ---- Overview ----
    ov = [f"{o['invited']} candidates were invited {period_in}; {o['all_forms_filled']} of them "
          f"have filled all forms ({_fmt(o.get('completion_rate_pct'), '%')}), "
          f"{o['rejected']} were rejected and {o['in_progress']} are still in progress."]
    if o.get("median_days_to_all_forms") is not None:
        ov.append(f"A candidate takes a median of {_days_text(o['median_days_to_all_forms'])} "
                  "from invite to all forms filled.")
    prev = o.get("previous_period")
    if prev:
        ov.append(f"The period before had {prev['invited']} invites and "
                  f"{prev['all_forms_filled']} candidates who filled all forms.")
    drops = [(f["funnel"][i - 1]["count"] - s["count"], s["step"])
             for i, s in enumerate(f["funnel"]) if i]
    big = max(drops, default=(0, None))
    if big[0] > 0:
        ov.append(f"The biggest drop is at \"{big[1]}\": {big[0]} candidates did not get past it.")
    overview = _section(
        f"{o['all_forms_filled']} of {o['invited']} invited candidates filled all forms." if o["invited"]
        else f"No candidates were invited {period_in}.", ov)

    # ---- Who ----
    best, worst = _best(cats), _worst(cats)
    who = []
    for r in cats:
        if r.get("too_few_to_judge"):
            who.append(f"{r['group']}: {r['invited']} invited, too few to judge.")
        else:
            who.append(f"{r['group']}: {r['invited']} invited, {r['all_forms_filled']} filled all forms "
                       f"({_fmt(r.get('completion_rate_pct'), '%')})"
                       + (f", median {_days_text(r['median_days_to_all_forms'])}"
                          if r.get("median_days_to_all_forms") is not None else "") + ".")
    band = _best(f["experienced_by_years"])
    if band:
        who.append(f"Among experienced candidates, the {band['group']} group completes best "
                   f"({_fmt(band['completion_rate_pct'], '%')}).")
    who_verdict = _lead_verdict(cats, best, "Target {g} candidates first.",
                                "Not enough candidates per group yet to pick one.")
    clear_lead = best and not who_verdict.startswith("No group")
    if clear_lead:
        actions.append({"priority": "high", "action": f"Put more of the hiring effort into {best['group']} candidates.",
                        "why": f"{_fmt(best['completion_rate_pct'], '%')} of them filled all forms, the best of any group."})
    elif best:
        actions.append({"priority": "low", "action": "Keep inviting a mix of candidate types for now.",
                        "why": f"Groups are close ({best['group']} leads with {_fmt(best['completion_rate_pct'], '%')}); "
                               "re-check when each group has more candidates."})
    if worst and worst is not best and (best["completion_rate_pct"] - worst["completion_rate_pct"]) >= LEAD_POINTS:
        actions.append({"priority": "medium", "action": f"Find out why {worst['group']} candidates drop out.",
                        "why": f"Only {_fmt(worst['completion_rate_pct'], '%')} filled all forms"
                               + (f"; most stop after they {worst['most_common_stop']}."
                                  if worst.get("most_common_stop") else ".")})
    who_section = _section(who_verdict, who)

    # ---- When ----
    judged_m = _judged(months)
    busiest = max(months, key=lambda r: r["invited"], default=None)
    best_m = _best(months)
    hist = f["period"]["history_months"]
    when = []
    if busiest:
        when.append(f"The busiest month so far was {busiest['group']} with {busiest['invited']} invites.")
    if best_m:
        when.append(f"{best_m['group']} had the best completion rate ({_fmt(best_m['completion_rate_pct'], '%')}).")
    when.append(f"There are {_fmt(hist)} months of data, starting {f['period']['first_invite']}. "
                + ("A full year is needed before seasonal advice can be trusted."
                   if hist < 12 else "That is enough to compare the same months across years."))
    when_section = _section(
        (f"So far {best_m['group']} worked best, but treat this as early evidence." if best_m and hist < 12
         else f"{best_m['group']} worked best." if best_m else "Not enough months of data to pick a season yet."),
        when)
    if len(judged_m) < 3:
        when_section["points"].append("Fewer than three months have enough candidates to compare.")

    # ---- Where ----
    best_s, best_src = _best(states), _best(sources)
    biggest_s = states[0] if states else None
    where = []
    if biggest_s:
        where.append(f"Most candidates come from {biggest_s['group']} ({biggest_s['invited']} invited).")
    if best_s:
        where.append(f"{best_s['group']} has the best completion rate ({_fmt(best_s['completion_rate_pct'], '%')}).")
    if f["location_not_given"]:
        where.append(f"{f['location_not_given']} candidates have not given a location yet.")
    if best_src:
        where.append(f"The best source is {best_src['group']}: {_fmt(best_src['completion_rate_pct'], '%')} "
                     f"of {best_src['invited']} filled all forms.")
        actions.append({"priority": "medium", "action": f"Use {best_src['group']} more as a hiring source.",
                        "why": f"It has the best completion rate of any source ({_fmt(best_src['completion_rate_pct'], '%')})."})
    where_section = _section(_lead_verdict(states, best_s, "Hire from {g} first.",
                                           "Not enough candidates per place yet to pick one."), where)

    # ---- Process ----
    pr = []
    slow_fill = max((x for x in proc["forms"] if (x["median_days_candidate_takes"] or 0) >= 0.5),
                    key=lambda x: x["median_days_candidate_takes"], default=None)
    slow_rev = max((x for x in proc["forms"] if (x["median_days_hr_takes"] or 0) >= 0.5),
                   key=lambda x: x["median_days_hr_takes"], default=None)
    sent_back = max((x for x in proc["forms"] if x["sent_back_pct"]),
                    key=lambda x: x["sent_back_pct"], default=None)
    if slow_fill:
        pr.append(f"Candidates take longest on the {slow_fill['form']}: a median of "
                  f"{_days_text(slow_fill['median_days_candidate_takes'])}.")
    if slow_rev:
        pr.append(f"HR takes longest to review the {slow_rev['form']}: a median of "
                  f"{_days_text(slow_rev['median_days_hr_takes'])}.")
    if sent_back:
        pr.append(f"The {sent_back['form']} is sent back most often ({_fmt(sent_back['sent_back_pct'], '%')} of reviews).")
    pr.append(f"{proc['in_progress_now']} candidates are in progress now, {proc['awaiting_hr_review_now']} "
              f"forms wait for HR ({proc['overdue_hr_reviews']} over {proc['hr_review_target_days']} days), "
              f"and {proc['idle_over_7_days']} candidates have been idle for over 7 days.")
    if proc["overdue_hr_reviews"]:
        actions.insert(0, {"priority": "high", "action": "Clear the overdue HR reviews.",
                           "why": f"{proc['overdue_hr_reviews']} forms have waited over "
                                  f"{proc['hr_review_target_days']} days for HR."})
    if proc["idle_over_7_days"]:
        actions.append({"priority": "medium", "action": "Send reminders to idle candidates.",
                        "why": f"{proc['idle_over_7_days']} candidates have done nothing for over 7 days."})
    if slow_fill:
        actions.append({"priority": "low", "action": f"Make the {slow_fill['form']} easier to fill.",
                        "why": f"It is the slowest form ({_days_text(slow_fill['median_days_candidate_takes'])} median)."})
    process = _section(
        f"{proc['overdue_hr_reviews']} HR reviews are overdue." if proc["overdue_hr_reviews"]
        else "No HR reviews are overdue.", pr)

    # ---- Salary ----
    sal = [f"{r['group']}: median expected CTC {_fmt(r['median_expected_ctc_lpa'])} LPA"
           + (f" (current {_fmt(r['median_current_ctc_lpa'])} LPA, about {_fmt(r['median_hike_asked_pct'], '%')} more)"
              if r.get("median_current_ctc_lpa") else "")
           + (f", notice {_fmt(r['median_notice_days'])} days" if r.get("median_notice_days") is not None else "")
           + "." for r in cats if r.get("median_expected_ctc_lpa") is not None]
    salary = _section("Salary asks by group are below." if sal else
                      "Not enough salary answers per group to compare yet.",
                      sal or ["Each group needs at least 3 salary answers before it is shown."])

    level = "low" if o["invited"] < 20 or hist < 6 else "medium" if hist < 12 else "high"
    return {
        "headline": overview["verdict"],
        "summary": [ov[0], who_section["verdict"], where_section["verdict"], process["verdict"]],
        "sections": {"overview": overview, "who": who_section, "when": when_section,
                     "where": where_section, "process": process, "salary": salary},
        "actions": actions[:6],
        "confidence": {"level": level,
                       "reason": f"Based on {o['invited']} candidates invited {period_in} and "
                                 f"{_fmt(hist)} months of history."},
    }


# ---------------------------------------------------------------------------
# 3. Model: rewrite the findings as a report
# ---------------------------------------------------------------------------

_PROMPT = """You are a hiring analyst writing for the head of a company who will
decide from your report alone, without looking at charts.

Below are FACTS (group totals from the onboarding system) and DRAFT findings
computed from them by fixed rules. Write a better report from them.

Rules:
- Use ONLY numbers that appear in FACTS. Never invent, estimate or extrapolate
  a number. You may name a group or month from FACTS.
- A group marked too_few_to_judge must not be called best or worst.
- "Completion" means the candidate filled all forms. Say "filled all forms",
  not "hired" or "onboarded".
- by_invite_month_all_time covers all history; history_months says how long
  that is. With under 12 months, say that month advice is early evidence and
  never base a high-priority action on a month.
- in_progress candidates have not finished yet. Never call a group's or a
  month's completion low without saying how many are still in progress;
  recent invites always look worse because they have had less time.
- A lead of under 10 percentage points between groups is not a clear winner.
- Write in plain words. Never show field names such as completion_rate_pct,
  too_few_to_judge or in_progress; say "completion rate", "too few to judge",
  "still in progress". Durations under 1 day: say "under a day".
- Plain, short sentences. No jargon, no markdown, no emojis.
- Be decisive: every section starts with a one-sentence verdict that answers
  its question, then 2 to 5 supporting points with numbers.
- Actions: 3 to 6, most important first, each with a concrete next step and
  the number that justifies it.

Return one JSON object exactly in this shape:
{{
  "headline": "one sentence",
  "summary": ["3 to 5 sentences a CEO reads first"],
  "sections": {{
    "overview": {{"verdict": "...", "points": ["..."]}},
    "who":      {{"verdict": "which category to target (fresher, experienced, consultant types, experience years)", "points": ["..."]}},
    "when":     {{"verdict": "which months to hire in", "points": ["..."]}},
    "where":    {{"verdict": "which states, cities and sources to hire from", "points": ["..."]}},
    "process":  {{"verdict": "how healthy the hiring process is and the bottleneck", "points": ["..."]}},
    "salary":   {{"verdict": "what each group asks for in salary and notice", "points": ["..."]}}
  }},
  "actions": [{{"priority": "high|medium|low", "action": "...", "why": "..."}}],
  "confidence": {{"level": "high|medium|low", "reason": "..."}}
}}

FACTS:
{facts}

DRAFT:
{draft}"""


def _llm_write(facts: dict, draft: dict) -> dict | None:
    endpoint = (settings.AZURE_OPENAI_ENDPOINT or "").rstrip("/")
    key, deployment = settings.AZURE_OPENAI_API_KEY, settings.AZURE_OPENAI_DEPLOYMENT
    if not (endpoint and key and deployment):
        print("[hiring_report] Azure OpenAI not configured; using the rule-based report")
        return None
    url = (f"{endpoint}/openai/deployments/{deployment}/chat/completions"
           f"?api-version={settings.AZURE_OPENAI_API_VERSION}")
    body = json.dumps({
        "messages": [
            {"role": "system", "content": "You return only valid JSON objects."},
            {"role": "user", "content": _PROMPT.format(
                facts=json.dumps(facts, indent=1, default=str),
                draft=json.dumps(draft, indent=1))},
        ],
        "max_completion_tokens": 6000,
    }).encode()
    req = urllib.request.Request(url, data=body, method="POST", headers={
        "Content-Type": "application/json", "api-key": key})
    try:
        with urllib.request.urlopen(req, timeout=settings.AI_REPORT_TIMEOUT) as resp:
            text = json.loads(resp.read())["choices"][0]["message"]["content"].strip()
    except (urllib.error.URLError, urllib.error.HTTPError, KeyError, IndexError,
            json.JSONDecodeError, TimeoutError, OSError) as exc:
        print(f"[hiring_report] model unavailable ({type(exc).__name__}); using the rule-based report")
        return None
    text = re.sub(r"^```(?:json)?|```$", "", text, flags=re.M).strip()
    m = re.search(r"\{.*\}", text, re.S)
    try:
        result = json.loads(m.group(0) if m else text)
    except json.JSONDecodeError:
        return None
    return result if isinstance(result, dict) else None


def _text(v, limit=400) -> str:
    text = re.sub(r"\s+", " ", str(v or "")).strip()
    # A field name that slipped through ("completion_rate_pct") reads as words.
    text = re.sub(r"\b[a-z]+(?:_[a-z]+)+\b",
                  lambda m: re.sub(r"_(pct|lpa|yrs)$", "", m.group(0)).replace("_", " "), text)
    return text[:limit]


def _clean(raw: dict, draft: dict) -> dict:
    """Type-check the model's report; anything missing or malformed comes from the draft."""
    out = {"headline": _text(raw.get("headline"), 200) or draft["headline"]}
    summary = [_text(s) for s in raw.get("summary") or [] if _text(s)] if isinstance(
        raw.get("summary"), list) else []
    out["summary"] = summary[:5] or draft["summary"]
    sections, got = {}, raw.get("sections") if isinstance(raw.get("sections"), dict) else {}
    for key in SECTIONS:
        s = got.get(key) if isinstance(got.get(key), dict) else {}
        points = [_text(p) for p in s.get("points") or [] if _text(p)] if isinstance(
            s.get("points"), list) else []
        verdict = _text(s.get("verdict"), 300)
        sections[key] = ({"verdict": verdict, "points": points[:6]} if verdict and points
                         else draft["sections"][key])
    out["sections"] = sections
    actions = []
    for a in raw.get("actions") or [] if isinstance(raw.get("actions"), list) else []:
        if isinstance(a, dict) and _text(a.get("action")):
            p = str(a.get("priority") or "medium").lower()
            actions.append({"priority": p if p in _PRIORITIES else "medium",
                            "action": _text(a.get("action"), 250), "why": _text(a.get("why"), 300)})
    out["actions"] = actions[:6] or draft["actions"]
    conf = raw.get("confidence") if isinstance(raw.get("confidence"), dict) else {}
    level = str(conf.get("level") or "").lower()
    rank = {"low": 0, "medium": 1, "high": 2}
    if level not in rank:
        out["confidence"] = draft["confidence"]
    else:
        # The model may lower confidence, never raise it above the rule-based level.
        cap = draft["confidence"]["level"]
        out["confidence"] = {"level": level if rank[level] <= rank[cap] else cap,
                             "reason": _text(conf.get("reason"), 300) or draft["confidence"]["reason"]}
    return out


def _numbers_in(obj) -> set[float]:
    found = set()

    def walk(v):
        if isinstance(v, bool):
            return
        if isinstance(v, (int, float)):
            found.update({float(v), float(round(v)), round(float(v), 1)})
        elif isinstance(v, str):
            found.update(float(x) for x in re.findall(r"\d+(?:\.\d+)?", v))
        elif isinstance(v, dict):
            for x in v.values():
                walk(x)
        elif isinstance(v, (list, tuple)):
            for x in v:
                walk(x)
    walk(obj)
    return found


def untraced_numbers(report: dict, facts: dict) -> list[str]:
    """Figures in the report that do not appear in the facts (small counts and years pass)."""
    known = _numbers_in(facts)
    texts = [report["headline"], *report["summary"], report["confidence"]["reason"]]
    for s in report["sections"].values():
        texts += [s["verdict"], *s["points"]]
    for a in report["actions"]:
        texts += [a["action"], a["why"]]
    odd = []
    for t in texts:
        for x in re.findall(r"\d+(?:\.\d+)?", t):
            v = float(x)
            if v <= 12 or 2000 <= v <= 2100 or v in known or round(v, 1) in known:
                continue
            if x not in odd:
                odd.append(x)
    return odd


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def generate(db, days: int, *, allow_llm: bool = True, note: str | None = None) -> dict:
    """Facts -> rule report -> (model report). Returns the report and what made it."""
    facts = build_facts(db, days)
    draft = rule_report(facts)
    report, generated_by = draft, "rules"
    if allow_llm and settings.AI_REPORT_ENABLED and facts["overview"]["invited"]:
        raw = _llm_write(facts, draft)
        if raw is not None:
            report, generated_by = _clean(raw, draft), "llm"
    if note:
        generated_by = "paused"
    return {
        "report": report,
        "facts": facts,
        "generated_by": generated_by,
        "model": settings.AZURE_OPENAI_DEPLOYMENT if generated_by == "llm" else None,
        "untraced_numbers": untraced_numbers(report, facts) if generated_by == "llm" else [],
        "note": note or ("Written by fixed rules: the AI model was not used or not available."
                         if generated_by == "rules" else None),
        "section_titles": SECTIONS,
    }
