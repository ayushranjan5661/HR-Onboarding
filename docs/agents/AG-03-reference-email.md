# Agent spec: INDUCTA-AG-03 Reference Email Assistant

| | |
|---|---|
| Type | enrichment |
| Config version | 1.0.0 (`backend/app/agent_control/registry.py`) |
| Risk tier / data class | low / confidential |
| Code | `backend/app/agents/reference_email.py` |
| Business owner | Not determined |

## Purpose
Reads the candidate's optional "Message to Hiring Team" and adapts each reference email.
For example: "reach them after 5 pm" goes in the mail, and "don't contact before the offer" becomes a private HR note.

## Information it takes in
The message (at most 2,000 characters), reference names and titles, and the position.

## Business rules
- The five feedback questions are fixed HR wording; the model never writes the mail.
- Timing and contact sentences go to the HR note, never into the mail.
- Output is length-capped and type-checked. A meaningless message changes nothing.

## Allowed actions
Return a mail note, identifiers and an HR note for each reference. HR decides what is sent.

## Authority limits
It sends nothing itself.

## Exception route
HR reviews and sends (human gate `hr_sends_reference_email`).

## Model
Azure OpenAI. Falls back to the standard template.

## Limits and paused behaviour
- Rate limit: 100 model calls/hour. Going over pauses the agent.
- Input guard: a message with instruction-like phrases is not sent to the model, and the standard template is used.
- Paused: the standard template is used, and HR edits it by hand.

## Targets and budgets
See `Inducta-Agent-Telemetry.json`. `timing_leak_count` must stay 0. Cost budget: Not determined.
