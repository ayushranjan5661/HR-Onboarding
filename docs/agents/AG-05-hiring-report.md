# Agent spec: INDUCTA-AG-05 Hiring Report

| | |
|---|---|
| Type | enrichment |
| Config version | 1.0.0 (`backend/app/agent_control/registry.py`) |
| Risk tier / data class | low / confidential |
| Code | `backend/app/agents/hiring_report.py` |
| Business owner | Not determined |

## Purpose
Writes a plain-English hiring report for the Master Admin, who can decide from it without reading the dashboard charts. It covers:
- invited vs all forms filled;
- which candidates to target (fresher, experienced by years, consultant types);
- which months and places to hire in;
- where the process is slow;
- salary and notice asks;
- what to do next.

## Information it takes in
Only group totals that `build_facts()` computes from the onboarding data: counts, rates and medians per category, experience band, invite month, state, city, source and position, plus per-form timings.
- No names, emails, phones, addresses, ID numbers or single-candidate values are sent to the model.
- A group with fewer than 3 candidates keeps its count but loses its rates and medians, so no one person's salary can be read off.
- Salary figures are group medians only (decided 2026-12-09).

## Business rules
- `rule_report()` always runs. It makes the best/worst/bottleneck calls and writes the full report itself. A lead under 10 percentage points is reported as "no clear winner".
- The model rewrites that report using only numbers in the facts. Its output is type-checked, and anything missing or malformed is taken from the rule report.
- The model may lower the confidence level but never raise it above the rule-based level.
- Any figure in the model's text that cannot be traced to the facts is listed under the report as "check before acting".
- Month advice is marked as early evidence until there is 12 months of history.

## Allowed actions
Writes one row to `ai_hiring_reports` (the report and the facts it came from). It changes no candidate, form or staff record.

## Authority limits
Advisory only. The Master Admin decides (human gate `master_admin_decides`).

## Exception route
If the model is unavailable or returns unusable output, the rule-written report is shown and labelled "Written by fixed rules".

## Model
Azure OpenAI (same deployment as AG-02), with a rule-only fallback.

## Access
Master Admin only (`/admin/dashboard/ai-report`, `/admin/dashboard/ai-reports`). Any other role gets 403.

## Limits and paused behaviour
- Rate limit: 30 model calls/hour (one per report). Going over pauses the agent.
- Input guard: positions, sources and cities are typed by candidates. If any contain instruction-like text, the model is skipped and the rule report is shown.
- Paused: the report is written by fixed rules from the same figures; no AI text.

## Targets and budgets
`pii_fields_in_llm_prompt` must stay 0. Untraced numbers per report should be 0. Cost budget: Not determined.
