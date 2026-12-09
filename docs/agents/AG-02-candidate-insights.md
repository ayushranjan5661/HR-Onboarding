# Agent spec: INDUCTA-AG-02 Candidate Insights

| | |
|---|---|
| Type | enrichment |
| Config version | 1.0.0 (`backend/app/agent_control/registry.py`) |
| Risk tier / data class | medium / restricted |
| Code | `backend/app/agents/insights.py` |
| Business owner | Not determined |

## Purpose
Gives HR a short summary of a candidate and flags inconsistencies worth a second look.

## Information it takes in
The candidate's submitted CIF, education and employment details.
Names, ID numbers, bank details, addresses, phones and dates of birth are never sent to the model.

## Business rules
- Deterministic checks for CTC ratio, experience versus dates, overlaps, reversed ranges, education chronology and DOB plausibility. These always run.
- The LLM reviews the narrative only. It must not repeat the rule checks, and duplicates are dropped.
- The LLM output is type-checked, and invalid flags are discarded.

## Allowed actions
Show a summary and flags to HR. It changes no record.

## Authority limits
Advisory only. A flag never changes the candidate's stage.

## Exception route
HR reviews every flag (human gate `hr_reviews_insights`).

## Model
Azure OpenAI, with rule-only fallback when the model is unavailable.

## Limits and paused behaviour
- Rate limit: 200 model calls/hour. Going over pauses the agent.
- Input guard: if the candidate's text contains instruction-like phrases, the model is skipped and only the rule checks are shown.
- Paused: no AI summary or flags; HR reviews the forms directly.

## Targets and budgets
See `Inducta-Agent-Telemetry.json`. `pii_fields_in_llm_prompt` must stay 0. Cost budget: Not determined.
