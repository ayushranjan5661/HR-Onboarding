"""Per-agent hooks, matching docs/Inducta-Agent-Telemetry.json.

Each agent's public functions are wrapped from outside: the agent modules
are not edited, and every hook only reads arguments and return values.

  AG-01 Smart Pre-fill        prefill.build_prefill / carry_documents, field_mapper.*
  AG-02 Candidate Insights    insights.generate (+ rule_based_flags, _drop_duplicates)
  AG-03 Reference Email       reference_email.generate (+ _identifiers, _TIMING)
  AG-04 Document Checking     doc_validator.validate(_path) / apply_to, doc_check_queue.*
  AG-05 Hiring Report         hiring_report.generate
"""
from __future__ import annotations

import functools
import hashlib
import re
import threading
import time

from app.telemetry import core

AG_PREFILL = "INDUCTA-AG-01"
AG_INSIGHTS = "INDUCTA-AG-02"
AG_REFEMAIL = "INDUCTA-AG-03"
AG_DOCCHECK = "INDUCTA-AG-04"
AG_REPORT = "INDUCTA-AG-05"


def _ref(value):
    """candidate_ref: the internal integer id only."""
    try:
        return int(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def _arg(args, kwargs, index, name):
    if name in kwargs:
        return kwargs[name]
    return args[index] if len(args) > index else None


# ===========================================================================
# AG-01 Smart Pre-fill Agent
# ===========================================================================
def _install_prefill():
    from app.agents import field_mapper, prefill

    # --- build_prefill: what a form is served ---------------------------
    def start(run, args, kwargs):
        run.fields["candidate_ref"] = _ref(_arg(args, kwargs, 1, "candidate_id"))
        run.fields["target_form"] = _arg(args, kwargs, 2, "target_form")
        run.fields["cache_hit"] = (prefill._CACHE is not None and
                                   (time.time() - prefill._CACHE_AT) <= prefill._CACHE_TTL)

    def finish(run, result, args, kwargs):
        target = run.fields.get("target_form")
        fields = (result or {}).get("fields", {}) or {}
        documents = (result or {}).get("documents", []) or []
        maps = prefill.mappings().get(target, {})            # cached; no LLM call
        mappable = len(maps.get("field", [])) + len(maps.get("document", []))
        served = len(fields) + len(documents)
        blocked = sorted(k for k in list(fields) + [d.get("target_field") for d in documents]
                         if (target, k) in field_mapper.BLOCKED_TARGETS)
        by = {}
        for f in list(fields.values()) + documents:
            by[f.get("decided_by")] = by.get(f.get("decided_by"), 0) + 1
        sources = sorted({f.get("source_form") for f in list(fields.values()) + documents} - {None})
        run.fields["source_form"] = ",".join(sources) or None
        run.fields["decided_by"] = by
        run.summary.update(
            fields_prefilled=len(fields), documents_offered=len(documents),
            mappable_targets=mappable,
            prefill_coverage_rate=round(served / mappable, 4) if mappable else None,
            blocked_target_prefill_count=len(blocked),
            blocked_targets=blocked,
            prefilled_field_keys=sorted(fields),       # keys only, for override analysis
        )
        if run.fields.get("trigger") == "my_prefill":
            core.emit("human_gate", run, gate="candidate_confirms_prefill",
                      target_form=target, fields_shown=len(fields),
                      documents_shown=len(documents))

    core.wrap_run(prefill, "build_prefill", AG_PREFILL, on_start=start, on_finish=finish)

    # --- carry_documents: copies on submit --------------------------------
    def carry_start(run, args, kwargs):
        run.fields["candidate_ref"] = _ref(_arg(args, kwargs, 1, "candidate_id"))
        run.fields["target_form"] = _arg(args, kwargs, 2, "target_form")
        run.scratch["carry_sources"] = 0

    def carry_finish(run, result, args, kwargs):
        attempted = run.scratch.get("carry_sources", 0)
        carried = len(result or [])
        failed = max(attempted - carried, 0)
        run.summary.update(documents_attempted=attempted, documents_carried=carried,
                           document_carryover_failures=failed,
                           document_carryover_failure_rate=(
                               round(failed / attempted, 4) if attempted else None))
        if failed:
            core.emit("exception", run, stage="carry_documents",
                      error_type="SourceFileUnavailable", handled=True, count=failed)

    core.wrap_run(prefill, "carry_documents", AG_PREFILL,
                  on_start=carry_start, on_finish=carry_finish, trigger="form_submit")

    def source_doc_after(run, state, result, args, kwargs):
        if "carry_sources" in run.scratch and result is not None:
            run.scratch["carry_sources"] += 1

    core.wrap_hook(prefill, "_source_document", after=source_doc_after)

    # --- mapping resolution (cache misses only) ---------------------------
    def resolve_before(run, args, kwargs):
        run.scratch["resolve"] = {"llm_called": False, "heuristic": False}
        return None

    def resolve_after(run, state, result, args, kwargs):
        target, kind = _arg(args, kwargs, 0, "target_form"), _arg(args, kwargs, 1, "kind")
        use_llm = _arg(args, kwargs, 2, "use_llm")
        use_llm = True if use_llm is None else use_llm
        r = run.scratch.pop("resolve", {})
        counts = {}
        for m in result or []:
            counts[m.get("decided_by")] = counts.get(m.get("decided_by"), 0) + 1
        run.fields["cache_hit"] = False
        s = run.summary
        s["mapping_resolutions"] = s.get("mapping_resolutions", 0) + 1
        if r.get("heuristic") and use_llm and r.get("llm_called"):
            s["heuristic_fallbacks"] = s.get("heuristic_fallbacks", 0) + 1
            core.emit("heuristic_fallback_used", run, target_form=target, kind=kind)
        core.emit("mappings_resolved", run, target_form=target, kind=kind,
                  decided_by=counts, llm_enabled=bool(use_llm))

    core.wrap_hook(field_mapper, "resolve", before=resolve_before, after=resolve_after)

    def llm_before(run, args, kwargs):
        if "resolve" in run.scratch:
            run.scratch["resolve"]["llm_called"] = True

    core.wrap_hook(field_mapper, "_llm_propose", before=llm_before)

    def heuristic_before(run, args, kwargs):
        if "resolve" in run.scratch:
            run.scratch["resolve"]["heuristic"] = True

    core.wrap_hook(field_mapper, "_heuristic", before=heuristic_before)

    def validate_after(run, state, result, args, kwargs):
        target, kind = _arg(args, kwargs, 0, "target_form"), _arg(args, kwargs, 1, "kind")
        proposals = _arg(args, kwargs, 2, "proposals") or []
        min_conf = _arg(args, kwargs, 3, "min_confidence") or 0.0
        llm = [p for p in proposals if isinstance(p, dict) and p.get("decided_by") == "llm"]
        if not llm:
            return
        kept = {m["target_field"] for m in result or [] if m.get("decided_by") == "llm"}
        rejected, seen = 0, set()
        for p in llm:
            tkey = p.get("target_field")
            if tkey in kept and tkey not in seen:
                seen.add(tkey)
                continue
            reason = _rejection_reason(field_mapper, target, kind, p, min_conf, seen)
            rejected += 1
            core.emit("llm_proposal_rejected", run, target_form=target, target_field=tkey,
                      rejection_reason=reason)
        s = run.summary
        s["llm_proposals"] = s.get("llm_proposals", 0) + len(llm)
        s["llm_proposals_rejected"] = s.get("llm_proposals_rejected", 0) + rejected
        s["llm_proposal_rejection_rate"] = round(
            s["llm_proposals_rejected"] / s["llm_proposals"], 4)

    core.wrap_hook(field_mapper, "_validate", after=validate_after)


def _rejection_reason(fm, target, kind, p, min_conf, seen) -> str:
    """Why `_validate` dropped a proposal (same checks, same order)."""
    tkey, sform, skey = p.get("target_field"), p.get("source_form"), p.get("source_field")
    if not (tkey and sform and skey):
        return "incomplete"
    if tkey in seen:
        return "duplicate_target"
    if tkey not in fm.labels_for(target, kind):
        return "unknown_target_key"
    if sform not in fm.UPSTREAM.get(target, []):
        return "not_upstream"
    if skey not in fm.labels_for(sform, kind):
        return "unknown_source_key"
    if (target, tkey) in fm.BLOCKED_TARGETS:
        return "blocked_target"
    try:
        conf = float(p.get("confidence", 0))
    except (TypeError, ValueError):
        conf = 0.0
    if conf < min_conf:
        return "low_confidence"
    return "claimed_by_curated"


# ===========================================================================
# AG-02 Candidate Insights Agent
# ===========================================================================
def _install_insights():
    from app.agents import insights

    def start(run, args, kwargs):
        run.fields["candidate_ref"] = _ref(_arg(args, kwargs, 1, "candidate_id"))
        current = run.scratch.get("caller_locals", {}).get("current")
        run.fields["requested_by"] = getattr(current, "id", None)
        run.summary.setdefault("pii_fields_in_llm_prompt", 0)

    def finish(run, result, args, kwargs):
        result = result or {}
        flags = result.get("flags", []) or []
        sev = {}
        for f in flags:
            key = f"{f.get('source')}_{f.get('severity')}"
            sev[key] = sev.get(key, 0) + 1
        generated_by = result.get("generated_by")
        run.fields.update(
            rule_flag_count=sum(1 for f in flags if f.get("source") != "llm"),
            llm_flag_count=sum(1 for f in flags if f.get("source") == "llm"),
            flags_dropped_duplicate=run.scratch.get("dropped", 0),
            generated_by=generated_by,
            model=result.get("model") or run.fields.get("model"),
            audit_timestamp=core._now(),
        )
        run.fields.setdefault("cost", None)
        run.summary.update(flags_by_source_severity=sev,
                           has_high_severity=any(f.get("severity") == "high" for f in flags))
        if generated_by == "llm":
            core.emit("llm_review_completed", run, flags_kept=run.fields["llm_flag_count"],
                      flags_dropped_duplicate=run.fields["flags_dropped_duplicate"])
        elif generated_by != "paused":
            core.emit("rule_only_fallback", run)
        core.emit("human_gate", run, gate="hr_reviews_insights", flags_shown=len(flags))

    core.wrap_run(insights, "generate", AG_INSIGHTS, on_start=start, on_finish=finish)

    def rules_after(run, state, result, args, kwargs):
        sev = {}
        for f in result or []:
            sev[f.get("severity")] = sev.get(f.get("severity"), 0) + 1
        checks = sorted({f.get("field") for f in result or []} - {None})
        core.emit("rule_flags_computed", run, by_severity=sev, fields_flagged=checks)

    core.wrap_hook(insights, "rule_based_flags", after=rules_after)

    def dedupe_after(run, state, result, args, kwargs):
        llm_flags = _arg(args, kwargs, 0, "llm_flags") or []
        run.scratch["dropped"] = len(llm_flags) - len(result or [])
        run.summary["llm_flags_before_dedupe"] = len(llm_flags)

    core.wrap_hook(insights, "_drop_duplicates", after=dedupe_after)


# ===========================================================================
# AG-03 Reference Email Assistant
# ===========================================================================
class _TimingProbe:
    """Stands in for reference_email._TIMING: same answers, and remembers which
    mail_note sentences matched (they are the ones moved to hr_note)."""

    def __init__(self, pattern):
        self._pattern = pattern

    def search(self, string, *args, **kwargs):
        m = self._pattern.search(string, *args, **kwargs)
        if m is not None:
            run = core.current_run()
            if run is not None and run.agent_id == AG_REFEMAIL:
                run.scratch.setdefault("timing", set()).add(hash(string))
        return m

    def __getattr__(self, name):
        return getattr(self._pattern, name)


def _install_reference_email():
    from app.agents import reference_email as re_mod

    def start(run, args, kwargs):
        details = _arg(args, kwargs, 0, "details")
        message = (getattr(details, "message_to_hiring_team", None) or "").strip()
        run.fields["candidate_ref"] = _ref(getattr(details, "candidate_id", None))
        run.fields["reference_count"] = sum(
            1 for n in (1, 2) if getattr(details, f"ref{n}_name", None))
        run.fields["message_length"] = min(len(message), 2000)
        run.fields["marker_stripped"] = "MESSAGE>>>" in message[:2000]
        if message:
            core.emit_after_start(run, "message_sanitised", message_length=run.fields["message_length"],
                      truncated=len(message) > 2000,
                      marker_stripped=run.fields["marker_stripped"])

    def finish(run, result, args, kwargs):
        result = result or {}
        generated_by = result.get("generated_by")
        refs = [result.get("ref1") or {}, result.get("ref2") or {}]
        pattern = getattr(re_mod._TIMING, "_pattern", re_mod._TIMING)
        leaks = sum(1 for r in refs for s in _sentences(r.get("mail_note", ""))
                    if pattern.search(s))
        moved = len(run.scratch.get("timing", ()))
        run.fields.update(
            identifier_count=sum(len(r.get("identifiers") or []) for r in refs),
            timing_sentences_moved=moved, generated_by=generated_by,
            model=run.fields.get("model"))
        run.fields.setdefault("cost", None)
        run.summary.update(
            has_message=run.fields.get("message_length", 0) > 0,
            meaningful=bool(result.get("meaningful")),
            references_enriched=sum(1 for r in refs if r.get("mail_note") or r.get("identifiers")),
            references_with_hr_note=sum(1 for r in refs if r.get("hr_note")),
            timing_leak_count=leaks,
            output_fields_rejected=run.scratch.get("rejected", 0),
            unreadable_json="unreadable" in (result.get("error") or ""),
        )
        if moved:
            core.emit("timing_moved_to_hr_note", run, sentences=moved)
        if generated_by == "none":
            error = result.get("error") or ""
            reason = ("no_message" if not run.summary["has_message"] else
                      "paused" if "paused by" in error else
                      "input_guard" if "instructions for the AI" in error else
                      "not_configured" if "not configured" in error else
                      "unreadable_json" if "unreadable" in error else
                      "call_failed" if "unavailable" in error else "other")
            run.fields["outcome"] = "standard_template"
            core.emit("standard_template_fallback", run, reason=reason)
        else:
            run.fields["outcome"] = "enriched"
        core.emit("human_gate", run, gate="hr_sends_reference_email",
                  references=run.fields["reference_count"])

    core.wrap_run(re_mod, "generate", AG_REFEMAIL, on_start=start, on_finish=finish)

    def ids_after(run, state, result, args, kwargs):
        raw = _arg(args, kwargs, 0, "raw")
        n_raw = len(raw) if isinstance(raw, list) else 0
        if n_raw > len(result or []):
            run.scratch["rejected"] = run.scratch.get("rejected", 0) + n_raw - len(result or [])

    core.wrap_hook(re_mod, "_identifiers", after=ids_after)

    if not isinstance(re_mod._TIMING, _TimingProbe):
        orig = re_mod._TIMING
        re_mod._TIMING = _TimingProbe(orig)
        core._patched.append((re_mod, "_TIMING", orig))


def _sentences(text: str) -> list[str]:
    return [s for s in re.split(r"(?<=[.!?])\s+", text or "") if s]


# ===========================================================================
# AG-04 Document Checking Agent
# ===========================================================================
_enqueued: dict[tuple[str, int], float] = {}
_enqueued_lock = threading.Lock()


def _install_doc_check():
    from app.agents import doc_check_queue, doc_validator as dv

    def _unverified_reason(note: str) -> str:
        note = (note or "").lower()
        if "paused by" in note:
            return "paused"
        if "switched off" in note:
            mode = (dv.settings.DOC_VALIDATION_MODE or "off").lower()
            return "ocr_missing" if mode in ("warn", "block") else "disabled"
        if "not checked" in note and "field" in note:
            return "unmapped_field"
        if "could not be read" in note:
            return "unreadable_file"
        return "unreadable_content"

    def validate_start(run, args, kwargs):
        _doc_candidate(run)
        data = _arg(args, kwargs, 0, "data")
        run.fields["upload_field"] = _arg(args, kwargs, 3, "field_key")
        if isinstance(data, (bytes, bytearray)):
            run.fields["file_sha256"] = hashlib.sha256(data).hexdigest()
        run.scratch.setdefault("ocr_passes", 0)

    core.wrap_run(dv, "validate", AG_DOCCHECK, on_start=validate_start,
                  on_finish=lambda run, v, a, k: _verdict_done(run, v, _unverified_reason))

    def path_start(run, args, kwargs):
        _doc_candidate(run)
        run.fields.setdefault("upload_field", _arg(args, kwargs, 3, "field_key"))
        run.scratch.setdefault("ocr_passes", 0)

    core.wrap_run(dv, "validate_path", AG_DOCCHECK, on_start=path_start,
                  on_finish=lambda run, v, a, k: _verdict_done(run, v, _unverified_reason))

    # validate() is the inner call of validate_path(); its hooks enrich the
    # outer run, so the sha256 is known there too.
    def extract_after(run, state, result, args, kwargs):
        if run.agent_id != AG_DOCCHECK:
            return
        run.scratch["ocr_passes"] = run.scratch.get("ocr_passes", 0) + 1
        run.fields["ocr_passes"] = run.scratch["ocr_passes"]
        core.emit("ocr_pass_completed", run, ocr_pass=run.scratch["ocr_passes"],
                  source=getattr(result, "source", None),
                  word_count=len((getattr(result, "text", "") or "").split()),
                  pages=getattr(result, "pages", None))

    core.wrap_hook(dv, "extract", after=extract_after)

    # --- background queue -------------------------------------------------
    orig_flush = doc_check_queue.flush_pending

    def _flush(db):
        rows = list(db.info.get("doc_checks", []))
        try:
            now = time.perf_counter()
            with _enqueued_lock:
                for row in rows:
                    try:
                        _enqueued[(type(row).__name__, row.id)] = now
                    except Exception:
                        pass
        except Exception:
            pass
        result = orig_flush(db)
        if rows:
            core.emit_standalone(AG_DOCCHECK, "queue_sample", queued=len(rows),
                                 queue_depth=_queue_depth(doc_check_queue))
        return result

    flush = functools.wraps(orig_flush)(_flush)
    flush.__inducta_wrapped__ = True
    if not getattr(doc_check_queue.flush_pending, "__inducta_wrapped__", False):
        doc_check_queue.flush_pending = flush
        core._patched.append((doc_check_queue, "flush_pending", orig_flush))

    def check_start(run, args, kwargs):
        key = (_arg(args, kwargs, 0, "model_name"), _arg(args, kwargs, 1, "row_id"))
        with _enqueued_lock:
            queued_at = _enqueued.pop(key, None)
        run.scratch["queued_at"] = queued_at
        run.fields["upload_row"] = f"{key[0]}:{key[1]}"
        run.summary["queue_wait_ms"] = (round((time.perf_counter() - queued_at) * 1000, 1)
                                        if queued_at else None)
        run.summary["queue_depth"] = _queue_depth(doc_check_queue)

    def check_finish(run, result, args, kwargs):
        queued_at = run.scratch.get("queued_at")
        if queued_at:
            run.summary["queued_to_result_ms"] = round(
                (time.perf_counter() - queued_at) * 1000, 1)
        if "verdict" not in run.scratch:
            run.fields["outcome"] = "skipped"      # row gone or already checked

    core.wrap_run(doc_check_queue, "_check", AG_DOCCHECK, on_start=check_start,
                  on_finish=check_finish, trigger="background_queue")

    # --- results written to rows; HR re-check disagreement -----------------
    orig_apply = dv.apply_to

    def apply_to(doc, verdict):
        before = core.safe(lambda: getattr(doc, "ai_status", None))
        trigger = core.caller_name(1)
        orig_apply(doc, verdict)
        core.safe(_after_apply, doc, verdict, before, trigger)

    def _after_apply(doc, verdict, before, trigger):
        run = core.current_run()
        if run is not None and run.agent_id == AG_DOCCHECK:
            run.fields["candidate_ref"] = _ref(getattr(doc, "candidate_id", None))
            run.summary["result_written"] = True
        if trigger == "recheck_documents" and before:
            core.emit_standalone(
                AG_DOCCHECK, "hr_recheck", candidate_ref=_ref(getattr(doc, "candidate_id", None)),
                upload_field=getattr(doc, "field_key", None), previous_status=before,
                new_status=verdict.status, disagreement=before != verdict.status)

    if not getattr(dv.apply_to, "__inducta_wrapped__", False):
        apply_to = functools.wraps(orig_apply)(apply_to)
        apply_to.__inducta_wrapped__ = True
        dv.apply_to = apply_to
        core._patched.append((dv, "apply_to", orig_apply))


def _doc_candidate(run) -> None:
    """candidate_ref for a check started from a route: HR's re-check has a
    `candidate_id` local; the candidate's own upload has `current`."""
    if run.fields.get("candidate_ref") is not None:
        return
    loc = run.scratch.get("caller_locals") or {}
    ref = _ref(loc.get("candidate_id"))
    current = loc.get("current")
    if ref is None and type(current).__name__ == "Candidate":
        ref = _ref(getattr(current, "id", None))
    if ref is not None:
        run.fields["candidate_ref"] = ref


def _queue_depth(doc_check_queue) -> int | None:
    try:
        return doc_check_queue._executor._work_queue.qsize()
    except Exception:
        return None


def _verdict_done(run, verdict, unverified_reason):
    if verdict is None or run.scratch.get("verdict_logged") is verdict:
        return
    run.scratch["verdict_logged"] = verdict
    run.scratch["verdict"] = verdict
    run.fields.update(ai_doc_type=verdict.doc_type, ai_confidence=verdict.score,
                      ai_status=verdict.status, ai_id_match=verdict.id_match)
    run.fields.setdefault("ocr_passes", run.scratch.get("ocr_passes", 0))
    run.fields["processing_ms"] = round((time.perf_counter() - run.started) * 1000, 1)
    run.summary["blocked"] = bool(verdict.blocked)
    if verdict.status == "UNVERIFIED":
        reason = unverified_reason(verdict.note)
        run.summary["unverified_reason"] = reason
        core.emit("exception", run, stage="validate", error_type=reason, handled=True)
    core.emit("validation_decided", run, ai_status=verdict.status,
              ai_doc_type=verdict.doc_type, ai_confidence=verdict.score)
    if verdict.id_match is False:
        core.emit("id_number_mismatch", run, ai_doc_type=verdict.doc_type)
    if verdict.status in ("UNCERTAIN", "MISMATCH"):
        core.emit("human_gate", run, gate="hr_reviews_document", ai_status=verdict.status)


# ===========================================================================
# AG-05 Hiring Report
# ===========================================================================
def _install_hiring_report():
    from app.agents import hiring_report

    def start(run, args, kwargs):
        run.fields["period_days"] = _arg(args, kwargs, 1, "days")
        current = run.scratch.get("caller_locals", {}).get("current")
        run.fields["requested_by"] = getattr(current, "id", None)
        run.summary.setdefault("pii_fields_in_llm_prompt", 0)   # group totals only

    def finish(run, result, args, kwargs):
        result = result or {}
        report = result.get("report") or {}
        generated_by = result.get("generated_by")
        run.fields.update(generated_by=generated_by, model=result.get("model"),
                          audit_timestamp=core._now())
        run.fields.setdefault("cost", None)
        run.summary.update(
            candidates_in_period=((result.get("facts") or {}).get("overview") or {}).get("invited"),
            actions=len(report.get("actions") or []),
            untraced_numbers=len(result.get("untraced_numbers") or []),
            confidence=(report.get("confidence") or {}).get("level"))
        if generated_by == "llm":
            core.emit("llm_report_completed", run, untraced_numbers=run.summary["untraced_numbers"])
        elif generated_by != "paused":
            core.emit("rule_only_fallback", run)
        core.emit("human_gate", run, gate="master_admin_decides")

    core.wrap_run(hiring_report, "generate", AG_REPORT, on_start=start, on_finish=finish)


# ===========================================================================
def install_all() -> None:
    for installer in (_install_prefill, _install_insights,
                      _install_reference_email, _install_doc_check, _install_hiring_report):
        core.safe(installer)
