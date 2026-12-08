"""Metrics and alert checks over the telemetry JSONL files.

    python -m app.telemetry.report                  # today (UTC)
    python -m app.telemetry.report --date 2026-12-07
    python -m app.telemetry.report --days 7 --json

Targets and alert thresholds are the proposed values from
docs/Inducta-Agent-Telemetry.json. Alerts are evaluated over the whole
report window, which is a coarser window than the spec's 15-minute /
1-hour rules: use this for daily review, not paging.
"""
from __future__ import annotations

import argparse
import json
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from app.telemetry import core


def _load(directory: Path, agent: str, days: list[str]) -> list[dict]:
    out = []
    for day in days:
        path = directory / f"{agent}_{day}.jsonl"
        if not path.is_file():
            continue
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                try:
                    out.append(json.loads(line))
                except ValueError:
                    continue
    return out


def _rate(n, d):
    return round(n / d, 4) if d else None


def _p95(values):
    values = sorted(v for v in values if isinstance(v, (int, float)))
    if not values:
        return None
    return values[min(len(values) - 1, int(round(0.95 * (len(values) - 1))))]


def _summaries(events, entrypoint=None):
    starts = {e["correlation_id"]: e.get("entrypoint") for e in events
              if e["event"] == "run_started"}
    return [e for e in events if e["event"] == "run_summary"
            and (entrypoint is None or starts.get(e["correlation_id"]) == entrypoint)]


def _count(events, name):
    return sum(1 for e in events if e["event"] == name)


# ---------------------------------------------------------------------------
def prefill(ev):
    serves = [s for s in _summaries(ev, "build_prefill") if s.get("trigger") == "my_prefill"]
    carries = _summaries(ev, "carry_documents")
    cov = [s["prefill_coverage_rate"] for s in serves if s.get("prefill_coverage_rate") is not None]
    resolutions = sum(s.get("mapping_resolutions", 0) for s in _summaries(ev))
    proposals = sum(s.get("llm_proposals", 0) for s in _summaries(ev))
    rejected = sum(s.get("llm_proposals_rejected", 0) for s in _summaries(ev))
    attempted = sum(s.get("documents_attempted", 0) for s in carries)
    failed = sum(s.get("document_carryover_failures", 0) for s in carries)
    hit = [s["duration_ms"] for s in serves if s.get("cache_hit")]
    miss = [s["duration_ms"] for s in serves if s.get("cache_hit") is False]
    m = {
        "prefill_requests": len(serves),
        "prefill_coverage_rate": round(sum(cov) / len(cov), 4) if cov else None,
        "candidate_override_rate": None,   # not captured yet: needs a submitted-vs-served diff at submit
        "llm_proposal_rejection_rate": _rate(rejected, proposals),
        "heuristic_fallback_rate": _rate(_count(ev, "heuristic_fallback_used"), resolutions),
        "blocked_target_prefill_count": sum(s.get("blocked_target_prefill_count", 0) for s in serves),
        "document_carryover_failure_rate": _rate(failed, attempted),
        "p95_ms_cache_hit": _p95(hit),
        "p95_ms_cache_miss": _p95(miss),
    }
    alerts = [
        ("blocked_target_prefill_count > 0", m["blocked_target_prefill_count"], lambda v: v > 0),
        ("heuristic_fallback_rate > 15%", m["heuristic_fallback_rate"], lambda v: v > 0.15),
        ("document_carryover_failure_rate > 2%", m["document_carryover_failure_rate"], lambda v: v > 0.02),
        ("prefill p95 on cache hit > 1.5 s", m["p95_ms_cache_hit"], lambda v: v > 1500),
    ]
    return m, alerts


def insights(ev):
    runs = _summaries(ev)
    llm_kept = sum(s.get("llm_flag_count", 0) or 0 for s in runs)
    llm_dropped = sum(s.get("flags_dropped_duplicate", 0) or 0 for s in runs)
    m = {
        "requests": len(runs),
        "insights_latency_p95_ms": _p95([s["duration_ms"] for s in runs]),
        "rule_only_fallback_rate": _rate(sum(1 for s in runs if s.get("generated_by") == "rule-only"), len(runs)),
        "pii_fields_in_llm_prompt": sum(s.get("pii_fields_in_llm_prompt", 0) or 0 for s in runs),
        "llm_flag_duplicate_drop_rate": _rate(llm_dropped, llm_kept + llm_dropped),
        "high_severity_flag_rate": _rate(sum(1 for s in runs if s.get("has_high_severity")), len(runs)),
        "exception_rate": _rate(sum(1 for s in runs if s.get("outcome") == "failed"), len(runs)),
    }
    alerts = [
        ("pii_fields_in_llm_prompt > 0", m["pii_fields_in_llm_prompt"], lambda v: v > 0),
        ("rule_only_fallback_rate > 10%", m["rule_only_fallback_rate"], lambda v: v > 0.10),
        ("insights_latency_p95 > 15 s", m["insights_latency_p95_ms"], lambda v: v > 15000),
        ("exception rate > 5%", m["exception_rate"], lambda v: v > 0.05),
    ]
    return m, alerts


def reference_email(ev):
    runs = _summaries(ev)
    with_msg = [s for s in runs if s.get("has_message")]
    llm_runs = [s for s in with_msg if s.get("llm_calls")]
    m = {
        "requests": len(runs),
        "enrichment_rate": _rate(sum(1 for s in with_msg if s.get("generated_by") != "none"), len(with_msg)),
        "timing_leak_count": sum(s.get("timing_leak_count", 0) or 0 for s in runs),
        "injection_marker_stripped_count": sum(1 for s in runs if s.get("marker_stripped")),
        "output_validation_reject_rate": _rate(
            sum(1 for s in llm_runs if s.get("unreadable_json") or s.get("output_fields_rejected")),
            len(llm_runs)),
        "reference_email_latency_p95_ms": _p95([s["duration_ms"] for s in runs]),
        "standard_template_fallback_rate_with_message": _rate(
            sum(1 for s in with_msg if s.get("generated_by") == "none"), len(with_msg)),
    }
    alerts = [
        ("timing_leak_count > 0", m["timing_leak_count"], lambda v: v > 0),
        ("standard_template_fallback rate (with message) > 10%",
         m["standard_template_fallback_rate_with_message"], lambda v: v > 0.10),
        ("injection_marker_stripped_count > 5", m["injection_marker_stripped_count"], lambda v: v > 5),
        ("reference_email_latency_p95 > 12 s", m["reference_email_latency_p95_ms"], lambda v: v > 12000),
    ]
    return m, alerts


def doc_check(ev):
    runs = [s for s in _summaries(ev) if s.get("ai_status")]
    n = len(runs)
    by = lambda st: sum(1 for s in runs if s.get("ai_status") == st)
    queued = [s.get("queued_to_result_ms") for s in runs if s.get("queued_to_result_ms") is not None]
    depths = [e.get("queue_depth") for e in ev if e.get("queue_depth") is not None]
    rechecks = [e for e in ev if e["event"] == "hr_recheck"]
    m = {
        "checks": n,
        "unverified_rate": _rate(by("UNVERIFIED"), n),
        "mismatch_rate": _rate(by("MISMATCH"), n),
        "uncertain_rate": _rate(by("UNCERTAIN"), n),
        "validation_latency_p95_ms": _p95(queued),
        "max_queue_depth": max(depths) if depths else None,
        "hr_recheck_disagreement_rate": _rate(sum(1 for e in rechecks if e.get("disagreement")), len(rechecks)),
        "ocr_missing_count": sum(1 for s in runs if s.get("unverified_reason") == "ocr_missing"),
    }
    alerts = [
        ("unverified_rate > 15%", m["unverified_rate"], lambda v: v > 0.15),
        ("queue_depth > 50", m["max_queue_depth"], lambda v: v > 50),
        ("validation_latency_p95 > 3 min", m["validation_latency_p95_ms"], lambda v: v > 180000),
        ("ocr_missing count > 0", m["ocr_missing_count"], lambda v: v > 0),
    ]
    return m, alerts


AGENTS = {
    "INDUCTA-AG-01": ("Smart Pre-fill Agent", prefill),
    "INDUCTA-AG-02": ("Candidate Insights Agent", insights),
    "INDUCTA-AG-03": ("Reference Email Assistant", reference_email),
    "INDUCTA-AG-04": ("Document Checking Agent", doc_check),
}


def build(directory: Path, days: list[str]) -> dict:
    report = {"days": days, "agents": {}}
    for agent_id, (name, fn) in AGENTS.items():
        metrics, alerts = fn(_load(directory, agent_id, days))
        firing = [label for label, value, test in alerts if value is not None and test(value)]
        report["agents"][agent_id] = {"name": name, "metrics": metrics, "alerts_firing": firing}
    return report


def main(argv=None) -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--date", help="last day of the window, YYYY-MM-DD (UTC); default today")
    ap.add_argument("--days", type=int, default=1, help="window length in days")
    ap.add_argument("--dir", help="telemetry directory; default TELEMETRY_DIR")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    end = date.fromisoformat(a.date) if a.date else datetime.now(timezone.utc).date()
    days = [(end - timedelta(days=i)).isoformat() for i in range(a.days)][::-1]
    directory = Path(a.dir) if a.dir else core.Config.load().directory
    report = build(directory, days)
    if a.json:
        print(json.dumps(report, indent=2))
        return
    print(f"Telemetry {days[0]} .. {days[-1]}  ({directory})")
    for agent_id, r in report["agents"].items():
        print(f"\n{agent_id}  {r['name']}")
        for k, v in r["metrics"].items():
            print(f"  {k:<46} {'-' if v is None else v}")
        for label in r["alerts_firing"]:
            print(f"  ALERT  {label}")


if __name__ == "__main__":
    main()
