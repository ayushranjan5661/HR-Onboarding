# Agent spec: INDUCTA-AG-04 Document Checking

| | |
|---|---|
| Type | decision |
| Config version | 1.0.0 (`backend/app/agent_control/registry.py`) |
| Risk tier / data class | medium / restricted (ID documents) |
| Code | `backend/app/agents/doc_validator.py`, `doc_check_queue.py`, `doc_lexicon.py` |
| Business owner | Not determined |

## Purpose
Checks that each upload is the kind of document its field asks for, such as a PAN card in the PAN field.
For PAN and Aadhaar, it also checks that the number matches the profile.

## Information it takes in
The file bytes, the field key, and the profile's name and ID numbers (compared locally only).

## Business rules
- Local Tesseract OCR only (14 Indian languages). No LLM ever sees an ID document.
- Score ≥ 80 for the expected type gives MATCH; ≤ 40 gives MISMATCH; anything between is UNCERTAIN; an unreadable file is UNVERIFIED.
- `DOC_VALIDATION_MODE`: `off` / `warn` (current) / `block` (refuse MISMATCH uploads).

## Allowed actions
Store a verdict on the document row. In `block` mode, refuse an upload that scores MISMATCH.

## Authority limits
In `warn` mode it only labels the file. It never deletes a file, and never changes the candidate's stage.

## Exception route
HR sees every verdict on the candidate page and verifies documents marked UNCERTAIN, MISMATCH or UNVERIFIED.

## Model
None. This is a rule-based rubric over OCR text.

## Limits and paused behaviour
- Rate limit: 600 checks/hour. Going over pauses the agent.
- Paused: uploads are stored as "not checked", and HR verifies each one. Background checks wait and are queued again when the agent is resumed.
  Uploads checked synchronously while the agent is paused keep their "paused" UNVERIFIED verdict. Re-run `backend/recheck_documents.py` if needed.

## Targets and budgets
See `Inducta-Agent-Telemetry.json`. Compute only, no token cost.
