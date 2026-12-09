"""Core of inducta-python-telemetry-shim: config, JSONL sink, run context.

Rules this module keeps (docs/Inducta-Agent-Telemetry.json):
  * Telemetry must never change what an agent returns or raises. Every hook
    runs inside a try/except; a failing hook is dropped, the agent carries on.
  * Records carry candidate_ref (the internal id), never names, ID numbers,
    bank details, addresses, phones or dates of birth. `_scrub` removes such
    keys as a last line of defence even if a hook passes one by mistake.
  * Files are JSONL, one per agent per day: <TELEMETRY_DIR>/<agent>_<date>.jsonl
"""
from __future__ import annotations

import contextvars
import functools
import json
import os
import sys
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

ADAPTER = "inducta-python-telemetry-shim"

_BACKEND_DIR = Path(__file__).resolve().parents[2]
_ENV_FILE = _BACKEND_DIR.parent / ".env"
_env_cache: dict[str, str] | None = None


def _dotenv() -> dict[str, str]:
    """TELEMETRY_* values from the project .env (the app's Settings class
    reads .env itself, so these keys are not in os.environ)."""
    global _env_cache
    if _env_cache is None:
        _env_cache = {}
        try:
            for line in _ENV_FILE.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if line.startswith("TELEMETRY_") and "=" in line:
                    k, v = line.split("=", 1)
                    _env_cache[k.strip()] = v.strip().strip('"').strip("'")
        except OSError:
            pass
    return _env_cache


def env(name: str, default: str | None = None) -> str | None:
    if name in os.environ:
        return os.environ[name]
    return _dotenv().get(name, default)


def _float(name: str) -> float:
    try:
        return float(env(name, "0") or 0)
    except ValueError:
        return 0.0


@dataclass
class Config:
    enabled: bool = True
    directory: Path = _BACKEND_DIR / "logs" / "telemetry"
    # Azure OpenAI price per 1,000 tokens; 0 leaves cost as null.
    price_input_per_1k: float = 0.0
    price_output_per_1k: float = 0.0

    @classmethod
    def load(cls) -> "Config":
        enabled = (env("TELEMETRY_ENABLED", "true") or "").strip().lower() not in (
            "0", "false", "no", "off")
        directory = Path(env("TELEMETRY_DIR", "") or (_BACKEND_DIR / "logs" / "telemetry"))
        if not directory.is_absolute():
            directory = _BACKEND_DIR / directory
        return cls(enabled, directory,
                   _float("TELEMETRY_PRICE_INPUT_PER_1K"),
                   _float("TELEMETRY_PRICE_OUTPUT_PER_1K"))


config = Config(enabled=False)   # switched on by install()


# ---------------------------------------------------------------------------
# Privacy guard
# ---------------------------------------------------------------------------
_FORBIDDEN_KEYS = {
    "name", "full_name", "candidate_name", "email", "phone", "mobile",
    "aadhaar", "aadhaar_number", "pan", "pan_number", "id_number",
    "bank", "bank_account", "account_number", "ifsc", "address",
    "dob", "date_of_birth", "message", "text", "prompt", "content",
    "value", "mail_note", "hr_note", "summary", "note", "ai_note",
}


def _scrub(obj):
    if isinstance(obj, dict):
        return {k: _scrub(v) for k, v in obj.items()
                if str(k).lower() not in _FORBIDDEN_KEYS}
    if isinstance(obj, (list, tuple)):
        return [_scrub(v) for v in obj]
    return obj


# ---------------------------------------------------------------------------
# Sink
# ---------------------------------------------------------------------------
_lock = threading.Lock()


def _write(record: dict) -> None:
    agent = record.get("agent_id") or "unknown"
    day = record["ts"][:10]
    line = json.dumps(_scrub(record), default=str, ensure_ascii=False)
    with _lock:
        config.directory.mkdir(parents=True, exist_ok=True)
        with open(config.directory / f"{agent}_{day}.jsonl", "a", encoding="utf-8") as fh:
            fh.write(line + "\n")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


# ---------------------------------------------------------------------------
# Runs
# ---------------------------------------------------------------------------
@dataclass
class Run:
    agent_id: str
    correlation_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    started: float = field(default_factory=time.perf_counter)
    fields: dict = field(default_factory=dict)     # the spec's logging fields
    summary: dict = field(default_factory=dict)    # extra run_summary counts
    scratch: dict = field(default_factory=dict)    # hook state, never written


_current: contextvars.ContextVar[Run | None] = contextvars.ContextVar(
    "inducta_telemetry_run", default=None)


def current_run() -> Run | None:
    return _current.get() if config.enabled else None


def safe(fn, *args, **kwargs):
    """Call a hook; swallow and drop anything it raises."""
    if fn is None:
        return None
    try:
        return fn(*args, **kwargs)
    except Exception:
        return None


def emit(event: str, run: Run | None = None, **data) -> None:
    run = run or current_run()
    if run is None or not config.enabled:
        return
    safe(_write, {"ts": _now(), "event": event, "agent_id": run.agent_id,
                  "correlation_id": run.correlation_id,
                  "candidate_ref": run.fields.get("candidate_ref"), **data})


def emit_after_start(run: Run, event: str, **data) -> None:
    """From an on_start hook: write this event just after run_started."""
    run.scratch.setdefault("after_start", []).append((event, data))


def emit_standalone(agent_id: str, event: str, candidate_ref=None, **data) -> None:
    """An event outside any run (e.g. a queue sample)."""
    if not config.enabled:
        return
    safe(_write, {"ts": _now(), "event": event, "agent_id": agent_id,
                  "correlation_id": uuid.uuid4().hex,
                  "candidate_ref": candidate_ref, **data})


def add_cost(run: Run, prompt_tokens: int, completion_tokens: int) -> float | None:
    s = run.summary
    s["prompt_tokens"] = s.get("prompt_tokens", 0) + (prompt_tokens or 0)
    s["completion_tokens"] = s.get("completion_tokens", 0) + (completion_tokens or 0)
    if not (config.price_input_per_1k or config.price_output_per_1k):
        return None
    cost = ((prompt_tokens or 0) * config.price_input_per_1k
            + (completion_tokens or 0) * config.price_output_per_1k) / 1000
    run.fields["cost"] = round((run.fields.get("cost") or 0) + cost, 6)
    return round(cost, 6)


def caller_name(depth: int = 2) -> str:
    """Name of the function that called the wrapped agent function, e.g.
    `my_prefill` (the candidate's GET) vs. an internal call during submit."""
    try:
        return sys._getframe(depth + 1).f_code.co_name
    except Exception:
        return ""


def caller_local(name: str, depth: int = 2):
    try:
        return sys._getframe(depth + 1).f_locals.get(name)
    except Exception:
        return None


# ---------------------------------------------------------------------------
# Wrapping
# ---------------------------------------------------------------------------
_patched: list[tuple[object, str, object]] = []


def _mark(wrapper, orig):
    wrapper.__inducta_wrapped__ = True
    wrapper.__wrapped__ = orig
    return wrapper


def _already(module, attr) -> bool:
    return getattr(getattr(module, attr), "__inducta_wrapped__", False)


def wrap_run(module, attr: str, agent_id: str, *, on_start=None, on_finish=None,
             trigger: str | None = None) -> None:
    """Make `module.attr` a run boundary: run_started, run_summary, and an
    exception event if it raises. A call nested inside a run of the same
    agent does not open a second run; its hooks enrich the outer run."""
    if _already(module, attr):
        return
    orig = getattr(module, attr)

    @functools.wraps(orig)
    def wrapper(*args, **kwargs):
        if not config.enabled:
            return orig(*args, **kwargs)
        parent = _current.get()
        if parent is not None and parent.agent_id == agent_id:
            safe(on_start, parent, args, kwargs)
            result = orig(*args, **kwargs)
            safe(on_finish, parent, result, args, kwargs)
            return result

        run = Run(agent_id)
        run.fields["trigger"] = trigger or caller_name(1)
        try:
            run.scratch["caller_locals"] = sys._getframe(1).f_locals
        except Exception:
            pass
        token = _current.set(run)
        try:
            safe(on_start, run, args, kwargs)
            emit("run_started", run, entrypoint=attr, trigger=run.fields["trigger"],
                 **(safe(_control_fields, agent_id) or {}))
            for name, data in run.scratch.pop("after_start", []):
                emit(name, run, **data)
            try:
                result = orig(*args, **kwargs)
            except BaseException as exc:
                emit("exception", run, stage=attr, error_type=type(exc).__name__,
                     handled=False)
                run.fields["outcome"] = "failed"
                safe(_summary, run)
                raise
            safe(on_finish, run, result, args, kwargs)
            if run.scratch.get("control_paused"):
                run.fields["outcome"] = "paused"     # app/agent_control held it back
            run.fields.setdefault("outcome", "completed")
            safe(_summary, run)
            return result
        finally:
            run.scratch.clear()
            _current.reset(token)

    setattr(module, attr, _mark(wrapper, orig))
    _patched.append((module, attr, orig))


def wrap_hook(module, attr: str, *, before=None, after=None) -> None:
    """Observe a call inside a run. `before(run, args, kwargs)` returns state
    passed to `after(run, state, result, args, kwargs)`. Outside a run the
    original is called untouched."""
    if _already(module, attr):
        return
    orig = getattr(module, attr)

    @functools.wraps(orig)
    def wrapper(*args, **kwargs):
        run = current_run()
        if run is None:
            return orig(*args, **kwargs)
        state = safe(before, run, args, kwargs) if before else None
        result = orig(*args, **kwargs)
        safe(after, run, state, result, args, kwargs)
        return result

    setattr(module, attr, _mark(wrapper, orig))
    _patched.append((module, attr, orig))


def _control_fields(agent_id: str) -> dict:
    """Safety-layer state in force when the run started (app/agent_control):
    kill switch, rate-limit use and the agent's config version."""
    from app import agent_control
    from app.agent_control import registry, state
    if not agent_control.installed():
        return {"kill_switch": "not_installed"}
    spec = registry.get(agent_id)
    return {"kill_switch": "paused" if state.is_paused(agent_id) else "clear",
            "rate_limit_used": state.usage(agent_id), "rate_limit_max": spec.max_calls,
            "config_version": spec.config_version}


def _summary(run: Run) -> None:
    duration_ms = round((time.perf_counter() - run.started) * 1000, 1)
    run.fields.setdefault("processing_ms", duration_ms)
    payload = {**run.summary, **run.fields, "duration_ms": duration_ms}
    payload.pop("candidate_ref", None)          # emit() adds it from the run
    emit("run_summary", run, **payload)


def uninstall() -> None:
    """Restore every wrapped function (used by tests)."""
    while _patched:
        module, attr, orig = _patched.pop()
        setattr(module, attr, orig)
    config.enabled = False
