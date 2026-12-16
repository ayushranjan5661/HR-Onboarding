"""Push INDUCTA agent telemetry (JSONL) to the AI CoE portal.

    python -m app.telemetry.ship            # send new lines from every file
    python -m app.telemetry.ship --check    # connection check only (GET)
    python -m app.telemetry.ship --dry-run  # show what would be sent
    python -m app.telemetry.ship --no-snapshot  # skip the daily snapshot

Before sending, app.telemetry.snapshot writes the day's agent_status,
control_change and kpi_snapshot records (skipped with --dry-run).

Settings (environment or the project .env):
    INDUCTA_TELEMETRY_TOKEN=...   # required, from the AI CoE portal admin
    TELEMETRY_INGEST_URL=...      # optional, defaults to the portal endpoint
    TELEMETRY_DIR=logs/telemetry  # same directory the agents write to

Each file keeps its progress in <file>.sent (lines already accepted), so a
line is sent once; a re-send after a crash is deduplicated by the portal.
Scheduled daily at 00:00 by the Windows task "INDUCTA Telemetry Push".
"""
from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

from app.telemetry import core

DEFAULT_URL = "https://aicoe-platform.azurewebsites.net/api/telemetry/ingest"
BATCH = 1000
# Fields the portal strips as personal data (docs 3.5). Kept in the local
# files for app.telemetry.report; dropped from what is sent.
_DROP_KEYS = {"requested_by", "file_sha256"}


def _setting(name: str) -> str | None:
    val = core.env(name)
    if val:
        return val
    try:   # core.env only reads TELEMETRY_* keys from .env
        for line in core._ENV_FILE.read_text(encoding="utf-8").splitlines():
            k, sep, v = line.strip().partition("=")
            if sep and k.strip() == name:
                return v.strip().strip('"').strip("'")
    except OSError:
        pass
    return None


def _request(url: str, token: str, body: bytes | None = None) -> dict:
    req = urllib.request.Request(
        url, data=body, method="POST" if body is not None else "GET",
        headers={"Authorization": f"Bearer {token}",
                 "Content-Type": "application/x-ndjson"})
    for attempt in range(5):
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            if e.code in (400, 401, 413):   # data or token problem: no retry
                raise RuntimeError(f"HTTP {e.code}: {e.read().decode()[:500]}")
        except urllib.error.URLError:
            pass
        time.sleep(2 ** attempt)
    raise RuntimeError("telemetry push failed after retries")


def _clean(line: str) -> str:
    rec = json.loads(line)
    for k in _DROP_KEYS:
        rec.pop(k, None)
    return json.dumps(rec, ensure_ascii=False)


def ship(path: Path, url: str, token: str, dry_run: bool = False) -> dict:
    marker = path.with_suffix(path.suffix + ".sent")
    done = int(marker.read_text() or 0) if marker.exists() else 0
    lines = [l for l in path.read_text(encoding="utf-8").splitlines() if l.strip()]
    totals = {"sent": 0, "accepted": 0, "duplicates": 0, "rejected": 0, "fieldsStripped": 0}
    for i in range(done, len(lines), BATCH):
        chunk = [_clean(l) for l in lines[i:i + BATCH]]
        totals["sent"] += len(chunk)
        if dry_run:
            continue
        res = _request(url, token, "\n".join(chunk).encode("utf-8"))
        for k in ("accepted", "duplicates", "rejected", "fieldsStripped"):
            totals[k] += int(res.get(k) or 0)
        if res.get("rejected"):
            print(f"  {path.name}: {res['rejected']} rejected {res.get('errors')}")
        marker.write_text(str(min(i + BATCH, len(lines))))
    return totals


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--check", action="store_true", help="connection check only")
    ap.add_argument("--dry-run", action="store_true", help="count, don't send")
    ap.add_argument("--no-snapshot", action="store_true",
                    help="don't write the agent status / KPI snapshot first")
    args = ap.parse_args(argv)

    from app.utils import dns_fallback   # scripts here have no DNS without it
    dns_fallback.install()

    url = _setting("TELEMETRY_INGEST_URL") or DEFAULT_URL
    token = _setting("INDUCTA_TELEMETRY_TOKEN")
    if not token and not args.dry_run:
        print("INDUCTA_TELEMETRY_TOKEN is not set (environment or .env)")
        return 2

    stamp = time.strftime("%Y-%m-%d %H:%M:%S")
    if args.check:
        print(stamp, _request(url, token))
        return 0

    if not (args.dry_run or args.no_snapshot):
        from app.telemetry import snapshot
        print(stamp, "snapshot", snapshot.write())

    directory = core.Config.load().directory
    failed = False
    for f in sorted(directory.glob("INDUCTA-*_*.jsonl")):
        try:
            t = ship(f, url, token, args.dry_run)
            if t["sent"]:
                print(f"{stamp} {f.name}: {t}")
            if t["fieldsStripped"]:
                print(f"  WARNING {f.name}: portal stripped {t['fieldsStripped']} field(s)")
        except Exception as exc:   # one bad file must not stop the others
            failed = True
            print(f"{stamp} {f.name}: FAILED {exc}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
