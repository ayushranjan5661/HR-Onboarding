# Agent spec: INDUCTA-AG-01 Smart Pre-fill

| | |
|---|---|
| Type | enrichment |
| Config version | 1.0.0 (`backend/app/agent_control/registry.py`) |
| Risk tier / data class | low / restricted (candidate personal data) |
| Code | `backend/app/agents/prefill.py`, `field_mapper.py` |
| Business owner | Not determined |

## Purpose
Spares the candidate from typing the same values and uploading the same files twice.
It fills later forms from what they already gave on the CIF and Document Collection.

## Information it takes in
The candidate id and the target form. It reads source values only from that candidate's own earlier forms.

## Business rules
- Curated field pairs come first and win any conflict.
- An LLM proposes mappings between **form labels only** (no candidate data). The heuristic matcher is the fallback.
- Every proposal must name a known target key and an upstream source form, and must meet `AI_MAPPING_MIN_CONFIDENCE` (0.75).
- Consent, declaration and BGV-specific evidence are never inherited (`BLOCKED_TARGETS`).

## Allowed actions
1. Suggest values on a form. The candidate sees and confirms them.
2. Copy an earlier upload into a form the candidate submits without that file. The file is duplicated, never shared.

## Authority limits
Only the same candidate's own data. It never overwrites a value or file the candidate provided.

## Exception route
The candidate is the human gate: they see every suggested value before submitting.

## Model
Azure OpenAI deployment from `.env`. It runs only when the mapping cache refreshes (every 6 h).

## Limits and paused behaviour
- Rate limit: 60 model calls/hour. Going over pauses the agent.
- Paused: forms open empty, nothing is carried over, and the candidate types and uploads everything.

## Targets and budgets
Proposed in `Inducta-Agent-Telemetry.json` (prefill coverage, rejection rate). Cost budget: Not determined.
