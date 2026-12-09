"""The INDUCTA agents as the LevelShift agent standard describes them.

This is the versioned per-agent configuration: identity, type, risk tier,
data class and the limits the safety layer enforces. Business rules stay in
each agent's own module; nothing here decides anything about a candidate.

Change a limit or a type -> bump that agent's `config_version` and update its
spec in docs/agents/. Telemetry stamps the version on every run, so an old
run still points at the configuration that applied at the time.
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class AgentSpec:
    agent_id: str
    name: str
    agent_type: str          # decision | enrichment | orchestrator
    risk_tier: str           # low | medium | high
    data_class: str          # internal | confidential | restricted
    config_version: str
    # Rate limit: more than `max_calls` model/OCR calls in `window_s` seconds
    # trips the pause switch by itself. A person (the Master Admin) resumes.
    max_calls: int
    window_s: int
    spec_doc: str
    paused_behaviour: str    # what happens instead while paused


AGENTS: dict[str, AgentSpec] = {a.agent_id: a for a in (
    AgentSpec(
        "INDUCTA-AG-01", "Smart Pre-fill", "enrichment", "low", "restricted", "1.0.0",
        max_calls=60, window_s=3600,          # LLM mapping calls; ~12 per cache refresh
        spec_doc="docs/agents/AG-01-smart-prefill.md",
        paused_behaviour="Forms open empty; the candidate types and uploads everything."),
    AgentSpec(
        "INDUCTA-AG-02", "Candidate Insights", "enrichment", "medium", "restricted", "1.0.0",
        max_calls=200, window_s=3600,         # LLM reviews
        spec_doc="docs/agents/AG-02-candidate-insights.md",
        paused_behaviour="No AI summary or flags; HR reviews the candidate's forms directly."),
    AgentSpec(
        "INDUCTA-AG-03", "Reference Email Assistant", "enrichment", "low", "confidential", "1.0.0",
        max_calls=100, window_s=3600,         # LLM drafts
        spec_doc="docs/agents/AG-03-reference-email.md",
        paused_behaviour="The standard reference email template is used; HR edits it by hand."),
    AgentSpec(
        "INDUCTA-AG-04", "Document Checking", "decision", "medium", "restricted", "1.0.0",
        max_calls=600, window_s=3600,         # OCR passes
        spec_doc="docs/agents/AG-04-document-checking.md",
        paused_behaviour="Uploads are accepted as 'not checked'; HR verifies each document."),
    AgentSpec(
        "INDUCTA-AG-05", "Hiring Report", "enrichment", "low", "confidential", "1.0.0",
        max_calls=30, window_s=3600,          # one model call per report
        spec_doc="docs/agents/AG-05-hiring-report.md",
        paused_behaviour="The report is written by fixed rules from the same figures; no AI text."),
)}


def get(agent_id: str) -> AgentSpec:
    try:
        return AGENTS[agent_id]
    except KeyError:
        raise KeyError(f"Unknown agent {agent_id!r}") from None
