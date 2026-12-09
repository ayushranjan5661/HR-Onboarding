"""Gates: the pause switch, rate limit and input guard put in front of each
agent's entry points, from outside, the way app/telemetry wraps them. No
agent module holds safety logic, and the gates hold no business rules: each
paused path is the "no AI" path the agent already has.

Installed before telemetry, so telemetry's run is the outer wrapper and
records what the gate did (kill_switch, rate_limit, input_guard, outcome).
"""
from __future__ import annotations

import functools

from app.agent_control import guard, registry, state

AG_PREFILL, AG_INSIGHTS, AG_REFEMAIL, AG_DOCCHECK, AG_REPORT = (
    "INDUCTA-AG-01", "INDUCTA-AG-02", "INDUCTA-AG-03", "INDUCTA-AG-04", "INDUCTA-AG-05")

PAUSED_NOTE = "paused by the Master Admin"
_patched: list[tuple[object, str, object]] = []


def _note(run_field: str, value) -> None:
    """Tell the telemetry run (if any) what the gate did. Never raises."""
    try:
        from app.telemetry import core
        run = core.current_run()
        if run is not None:
            run.fields[run_field] = value
            if run_field == "kill_switch" and value == "paused":
                run.scratch["control_paused"] = True
    except Exception:
        pass


def _paused(agent_id: str) -> bool:
    if state.is_paused(agent_id):
        _note("kill_switch", "paused")
        return True
    _note("kill_switch", "clear")
    return False


def _limited(agent_id: str) -> bool:
    """True when this call is over the rate limit (the agent is now paused)."""
    if state.allow_call(agent_id):
        _note("rate_limit", "ok")
        return False
    _note("rate_limit", "tripped")
    _note("kill_switch", "paused")
    return True


def _guarded(found: list[str]) -> bool:
    if found:
        _note("input_guard", found)
        return True
    return False


def _wrap(module, attr: str, gate) -> None:
    """Replace module.attr with gate(orig) (idempotent)."""
    orig = getattr(module, attr)
    if getattr(orig, "__agent_control__", False):
        return
    wrapper = functools.wraps(orig)(gate(orig))
    wrapper.__agent_control__ = True
    setattr(module, attr, wrapper)
    _patched.append((module, attr, orig))


# ---------------------------------------------------------------------------
def install_all() -> None:
    from app.agents import (doc_check_queue, doc_validator, field_mapper, hiring_report,
                            insights, prefill, reference_email)

    # AG-01 Smart Pre-fill: paused -> nothing offered or carried.
    _wrap(prefill, "build_prefill", lambda orig: lambda db, candidate_id, target_form, *a, **k: (
        {"fields": {}, "documents": [], "paused": True,
         "company_labels": prefill.company_labels(db, candidate_id)}
        if _paused(AG_PREFILL) else orig(db, candidate_id, target_form, *a, **k)))
    _wrap(prefill, "carry_documents", lambda orig: lambda *a, **k: (
        [] if _paused(AG_PREFILL) else orig(*a, **k)))
    # Model calls: over the limit or paused -> the heuristic matcher decides.
    _wrap(field_mapper, "_llm_propose", lambda orig: lambda *a, **k: (
        [] if _paused(AG_PREFILL) or _limited(AG_PREFILL) else orig(*a, **k)))

    # AG-02 Candidate Insights: paused -> no AI output at all.
    _wrap(insights, "generate", lambda orig: lambda *a, **k: (
        {"summary": "", "flags": [], "generated_by": "paused", "model": None,
         "note": f"Candidate Insights is {PAUSED_NOTE}. Review the forms directly."}
        if _paused(AG_INSIGHTS) else orig(*a, **k)))

    def llm_review(orig):
        def gate(ctx, *a, **k):
            # Same keys insights._llm_review sends to the model.
            sent = {key: ctx.get(key) for key in ("cif", "education", "employment")}
            if _guarded(guard.scan_values(sent)) or _limited(AG_INSIGHTS):
                return None                        # rule-only result
            return orig(ctx, *a, **k)
        return gate
    _wrap(insights, "_llm_review", llm_review)

    # AG-03 Reference Email: paused / guarded / limited -> standard template.
    def ref_generate(orig):
        def gate(details, *a, **k):
            if _paused(AG_REFEMAIL):
                return reference_email._result(
                    "none", error=f"The AI assistant is {PAUSED_NOTE}; using the standard template.")
            message = (getattr(details, "message_to_hiring_team", None) or "").strip()
            if message:
                if _guarded(guard.scan(message)):
                    return reference_email._result(
                        "none", error="The candidate's message contains instructions for the AI, "
                                      "so it was not used; using the standard template.")
                if _limited(AG_REFEMAIL):
                    return reference_email._result(
                        "none", error=f"The AI assistant is {PAUSED_NOTE} (rate limit); "
                                      "using the standard template.")
            return orig(details, *a, **k)
        return gate
    _wrap(reference_email, "generate", ref_generate)

    # AG-04 Document Checking: paused / limited -> UNVERIFIED, HR checks it.
    # validate_path calls the module-level validate, so this covers both.
    def validate(orig):
        def gate(*a, **k):
            if _paused(AG_DOCCHECK) or _limited(AG_DOCCHECK):
                return doc_validator.Verdict(
                    doc_validator.UNVERIFIED,
                    note=f"Document check is {PAUSED_NOTE}; HR will verify this file.")
            return orig(*a, **k)
        return gate
    _wrap(doc_validator, "validate", validate)
    # AG-05 Hiring Report: paused -> the rule-written report from the same figures.
    _wrap(hiring_report, "generate", lambda orig: lambda db, days, *a, **k: (
        orig(db, days, allow_llm=False,
             note=f"The AI hiring report is {PAUSED_NOTE}; this report is written by fixed rules.")
        if _paused(AG_REPORT) else orig(db, days, *a, **k)))
    # Positions, sources and cities are typed by candidates: scan before the model sees them.
    _wrap(hiring_report, "_llm_write", lambda orig: lambda facts, *a, **k: (
        None if _guarded(guard.scan_values(facts)) or _limited(AG_REPORT) else orig(facts, *a, **k)))

    # Background checks wait while paused (the row stays unchecked) and are
    # queued again when the agent is resumed.
    _wrap(doc_check_queue, "_check", lambda orig: lambda *a, **k: (
        None if state.is_paused(AG_DOCCHECK) else orig(*a, **k)))


def on_resume(agent_id: str) -> int:
    """Catch up on work held back while paused. Returns rows queued."""
    if agent_id == AG_DOCCHECK:
        from app.agents import doc_check_queue
        return doc_check_queue.requeue_unchecked()
    return 0


def uninstall() -> None:
    while _patched:
        module, attr, orig = _patched.pop()
        setattr(module, attr, orig)


__all__ = ["install_all", "uninstall", "on_resume", "registry"]
