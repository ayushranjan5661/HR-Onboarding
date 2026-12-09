from app.utils import dns_fallback

# Before anything opens a connection: this machine's endpoint protection
# blocks Python's own DNS when the server runs as a program, which broke
# every Azure OpenAI and Zoho call. See app/utils/dns_fallback.py.
dns_fallback.install()

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.config import settings
from app.routers import (admin, agents, auth, candidate, dashboard, declaration, hr, manager,
                         referee, zoho)
from app import agent_control, telemetry

# Shared safety layer for the AI agents (pause switch, rate limit, input
# guard; app/agent_control). Installed first so telemetry, wrapped around it,
# records what each gate did.
agent_control.install()

# Agent telemetry as JSONL (app/telemetry); wraps the agents from outside and
# never changes what they return. TELEMETRY_ENABLED=false switches it off.
telemetry.install()

app = FastAPI(title="HR Onboarding System", version="1.0.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    # Lets the page read the download filename (e.g. the Reference Check PDF).
    expose_headers=["Content-Disposition"],
)

app.include_router(auth.router)
app.include_router(hr.router)
app.include_router(manager.router)
app.include_router(agents.router)   # before admin: /admin/agents is Master Admin only
app.include_router(dashboard.router)   # /admin/dashboard: Master Admin only
app.include_router(admin.router)
app.include_router(candidate.router)
app.include_router(referee.router)
app.include_router(declaration.router)
app.include_router(zoho.router)


@app.on_event("startup")
def _requeue_document_checks():
    # Files uploaded just before a restart lost their queued check; run them now.
    from app.agents import doc_check_queue
    try:
        n = doc_check_queue.requeue_unchecked()
        if n:
            print(f"[doc_check_queue] re-queued {n} unchecked document(s)")
    except Exception as exc:   # never block startup on this
        print(f"[doc_check_queue] requeue failed: {type(exc).__name__}: {exc}")


@app.get("/")
def health():
    return {"status": "ok", "service": "HR Onboarding System"}
