# INDUCTA agents and the LevelShift agent standard

We bring the existing agents into the standard using toolkit **Option 2**
("wrap, don't rebuild"). This file covers steps 1–3: the inventory, the specs,
and the map of which controls are in place and where the gaps are.
Steps 4–5 are in the code: the safety layer `backend/app/agent_control/` and
the telemetry in `backend/app/telemetry/`.

Source: *LevelShift Agent Builder Toolkit*, Nov 2026 (Agent Starter Kit 1.1.0, STS v2.0.0).

## 1. Inventory

Each of these counts as an agent because it makes its own decision or suggestion.
Zoho push and PDF generation are not agents: a person triggers each one and they decide nothing.

| ID | Agent | Type | Risk | Data class | Model | Spec |
|---|---|---|---|---|---|---|
| INDUCTA-AG-01 | Smart Pre-fill | enrichment | low | restricted | Azure OpenAI (mapping only) + curated rules + heuristic | [AG-01](AG-01-smart-prefill.md) |
| INDUCTA-AG-02 | Candidate Insights | enrichment | medium | restricted | Azure OpenAI + rule-based checks | [AG-02](AG-02-candidate-insights.md) |
| INDUCTA-AG-03 | Reference Email Assistant | enrichment | low | confidential | Azure OpenAI | [AG-03](AG-03-reference-email.md) |
| INDUCTA-AG-04 | Document Checking | decision | medium | restricted | Rule-based rubric over local Tesseract OCR (no LLM) | [AG-04](AG-04-document-checking.md) |
| INDUCTA-AG-05 | Hiring Report | enrichment | low | confidential | Azure OpenAI over group totals + rule-based report | [AG-05](AG-05-hiring-report.md) |

There is no orchestrator. The onboarding flow is the app's form sequence, and each agent is called from its own endpoint.

Platform: custom build (FastAPI, PostgreSQL, Azure App Service). It is declared once for all agents.
The per-agent configuration (type, risk, data class, limits, version) is in
`backend/app/agent_control/registry.py`. It is versioned: any change bumps `config_version`.

## 2. Controls map: the ten go-live tests

| # | Control | Status | Where |
|---|---|---|---|
| 1 | Pause switch | **In place** | `agent_control/state.py` + `gates.py`. Master Admin only (`/admin/agents`, portal page *AI Agents*). Every agent has a person path while paused. |
| 2 | Rate limit trips the pause | **In place** | Per-agent limit in `registry.py`. Going over it pauses the agent, writes an audit row as "System (rate limit)", and the Master Admin resumes. |
| 3 | Input guard | **In place** for AG-02, AG-03 | `agent_control/guard.py`. Instruction-like text never reaches the model; the agent takes its no-AI path. AG-01 sends only our own form labels, and AG-04 has no model, so neither is exposed. |
| 4 | No double actions | **In place (existing code)** | AG-04 skips rows already checked and caches by file hash. AG-01 never carries a file that already exists. AG-02 and AG-03 take no actions. *Gap: no dedicated test yet.* |
| 5 | Rule versions | **Partial** | `config_version` is stamped on every telemetry run. *Gap: verdicts stored on document rows do not carry a rules version.* |
| 6 | Fresh precedents | **N/A** | No agent uses past cases. |
| 7 | Layers kept apart | **In place** | The safety layer holds no business rules, and agent modules hold no safety code. Both are wrapped from outside. |
| 8 | Valid telemetry (STS v2) | **Gap** | Records follow `Inducta-Agent-Telemetry.json` v1.0-draft, not STS v2.0.0's 12 core fields. Each run now also carries `kill_switch`, `rate_limit_used/max` and `config_version`. Next: map to the STS v2 schema (portal → *View Schema*) and check records in the portal Validator. |
| 9 | Tamper-proof audit | **Partial** | `staff_audit_log` has no edit or delete path in the app. *Gap: the database does not enforce it. Add a trigger or revoke UPDATE/DELETE for the app role.* |
| 10 | Knows when to stop | **In place** | Each agent ends at a human gate: the candidate confirms prefill, HR reviews insights, HR sends the email, HR verifies the documents. Every failure falls back to the no-AI path. |

Also outside the ten tests: the kit requires **one shared reasoning prompt** (`prompts/layer3-reasoning.hbs`).
AG-01, AG-02 and AG-03 each have their own prompt. *Gap: move them to the shared template once we have the kit ZIP.*

## 3. Who controls what

- **Master Admin** (the developer account) is the only role that can see the AI Agents page, pause or resume an agent, or read the agent rows in the audit trail.
  Every other role gets 403 on `/admin/agents`.
- **Business owner**: Not determined. Should be the HR lead who owns the onboarding rules.
- **Executive sponsor**: Not determined.

## 4. Before go-live: the toolkit's five checks

1. Spec complete, with no placeholders left: **no**. The owners and the sponsor are "Not determined".
2. Config validated and versioned: **yes** (`registry.py`, v1.0.0).
3. Safety controls in place or wrapped: **mostly**. See gaps 4, 5 and 9.
4. Telemetry valid from a real run: **no**. STS v2 mapping is pending (gap 8).
5. All ten tests passing: **no**. `tests/test_agent_control.py` covers tests 1, 2 and 3, and the control fields of test 8. Tests 4, 5, 7, 9 and 10 need dedicated tests.
