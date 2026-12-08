"""connector_call events for the agents' Azure OpenAI calls.

The agents call `urllib.request.urlopen` directly. This wraps it, but only
acts when (a) an agent run is active on this thread and (b) the URL is an
Azure OpenAI chat-completions call. Every other request (Zoho, DNS
fallback, ...) goes straight to the original function.

The response is handed back inside a thin proxy that reads the token usage
off the body the agent itself reads; the agent gets the same bytes.
Nothing from the prompt or the answer is logged, except that for the
Candidate Insights agent the request body is scanned for excluded PII keys
(pii_fields_in_llm_prompt, which must stay 0).
"""
from __future__ import annotations

import functools
import json
import re
import time
import urllib.request

from app.telemetry import core

_PII_KEY = re.compile(
    r'\\?"(aadhaar\w*|pan|pan_number|bank\w*|account_number|ifsc\w*|'
    r'\w*address\w*|phone\w*|mobile\w*|dob|date_of_birth|candidate_name|full_name)\\?"\s*:',
    re.I)
_PII_SCANNED_AGENTS = {"INDUCTA-AG-02"}

_orig_urlopen = None


def _target(url) -> str:
    return url.full_url if isinstance(url, urllib.request.Request) else str(url)


def _deployment(target: str) -> str | None:
    m = re.search(r"/openai/deployments/([^/]+)/", target)
    return m.group(1) if m else None


def _inspect(run: core.Run, url, target: str) -> dict:
    info = {"model": _deployment(target)}
    run.fields["model"] = info["model"]
    if run.agent_id in _PII_SCANNED_AGENTS and isinstance(url, urllib.request.Request):
        body = json.loads(url.data or b"{}")
        text = " ".join(str(m.get("content", "")) for m in body.get("messages", []))
        hits = len(_PII_KEY.findall(text))
        run.summary["pii_fields_in_llm_prompt"] = (
            run.summary.get("pii_fields_in_llm_prompt", 0) + hits)
        info["pii_fields_in_llm_prompt"] = hits
    return info


def _record(run: core.Run, info: dict, t0: float, status, data: bytes | None = None,
            error: BaseException | None = None) -> None:
    usage = {}
    if data:
        try:
            usage = json.loads(data).get("usage") or {}
        except (ValueError, AttributeError):
            usage = {}
    pt, ct = usage.get("prompt_tokens"), usage.get("completion_tokens")
    cost = core.add_cost(run, pt or 0, ct or 0) if usage else None
    run.summary["llm_calls"] = run.summary.get("llm_calls", 0) + 1
    core.emit("connector_call", run,
              provider="azure_openai", operation="chat", model=info.get("model"),
              latency_ms=round((time.perf_counter() - t0) * 1000, 1),
              status="error" if error else "ok", http_status=status,
              error_type=type(error).__name__ if error else None,
              prompt_tokens=pt, completion_tokens=ct,
              total_tokens=usage.get("total_tokens"), cost=cost,
              pii_fields_in_llm_prompt=info.get("pii_fields_in_llm_prompt"))
    if error is not None:
        core.emit("exception", run, stage="connector_call",
                  error_type=type(error).__name__, handled=True)


class _ResponseProxy:
    """Behaves as the HTTP response; records usage on the first full read."""

    def __init__(self, resp, run, info, t0):
        self._resp, self._run, self._info, self._t0 = resp, run, info, t0
        self._recorded = False

    def read(self, *args, **kwargs):
        data = self._resp.read(*args, **kwargs)
        if not self._recorded:
            self._recorded = True
            core.safe(_record, self._run, self._info, self._t0,
                      getattr(self._resp, "status", None),
                      data if not args and not kwargs else None)
        return data

    def __enter__(self):
        self._resp.__enter__()
        return self

    def __exit__(self, *exc):
        return self._resp.__exit__(*exc)

    def __iter__(self):
        return iter(self._resp)

    def __getattr__(self, name):
        return getattr(self._resp, name)


def install() -> None:
    global _orig_urlopen
    if getattr(urllib.request.urlopen, "__inducta_wrapped__", False):
        return
    _orig_urlopen = orig = urllib.request.urlopen

    @functools.wraps(orig)
    def urlopen(url, *args, **kwargs):
        run = core.current_run()
        target = core.safe(_target, url) or ""
        if run is None or "/openai/deployments/" not in target:
            return orig(url, *args, **kwargs)
        info = core.safe(_inspect, run, url, target) or {}
        t0 = time.perf_counter()
        try:
            resp = orig(url, *args, **kwargs)
        except BaseException as exc:
            core.safe(_record, run, info, t0, getattr(exc, "code", None), None, exc)
            raise
        return _ResponseProxy(resp, run, info, t0)

    urlopen.__inducta_wrapped__ = True
    urlopen.__wrapped__ = orig
    urllib.request.urlopen = urlopen
    core._patched.append((urllib.request, "urlopen", orig))
