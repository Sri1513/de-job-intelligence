#!/usr/bin/env python3
"""Windows supervisor for the Antigravity job-ops runner (Day 7).

Stdlib only. Dry-run by default; pass --live to actually launch runs.

What it does:
- Watches state/heartbeat.json (runner liveness) and state/quota.json
  (quota state written after ops_report_run bookkeeping).
- If quota is exhausted, sleeps until expected_resume_at, runs a tiny
  canary check, then relaunches the configured run command so work
  kick-starts when tokens come back.
- Night mode (19:00-08:00 America/New_York): external-ATS backlog only.
  The run command gets JOB_OPS_MODE=night_ats; LinkedIn scraping is
  forbidden in that window (account safety, see RULES.md).
- Never holds secrets: the ops MCP token lives in Antigravity's own MCP
  config on the laptop, not here.

State file shapes (written by the runner):
  heartbeat.json: {"ts": "<iso8601>", "agent": "antigravity",
                   "status": "running|idle|quota_exhausted"}
  quota.json:     {"status": "active|exhausted",
                   "expected_resume_at": "<iso8601 or null>"}

Config (supervisor.json next to this file, all optional):
  {"run_command": ["antigravity", "run", "--workspace", "C:\\\\job-ops"],
   "state_dir": "C:\\\\job-ops\\\\state",
   "poll_seconds": 60,
   "stale_heartbeat_seconds": 1800,
   "canary_command": null}
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")
LINKEDIN_START_HOUR = 8   # 8am ET
LINKEDIN_END_HOUR = 19    # 7pm ET

DEFAULTS = {
    # Placeholder: set the real Antigravity launch command in
    # supervisor.json on the laptop.
    "run_command": ["antigravity", "run", "--workspace", r"C:\job-ops"],
    "state_dir": r"C:\job-ops\state",
    "poll_seconds": 60,
    "stale_heartbeat_seconds": 1800,
    "canary_command": None,
}


def log(msg: str) -> None:
    print(f"[{datetime.now(ET).isoformat(timespec='seconds')}] {msg}", flush=True)


def load_config(path: Path | None) -> dict:
    cfg = dict(DEFAULTS)
    candidate = path or (Path(__file__).resolve().parent / "supervisor.json")
    if candidate.is_file():
        cfg.update(json.loads(candidate.read_text(encoding="utf-8")))
        log(f"config loaded from {candidate}")
    else:
        log("no supervisor.json found; using defaults (placeholder command)")
    return cfg


def read_json(path: Path) -> dict | None:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def parse_ts(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def mode_for(now_et: datetime) -> str:
    """LinkedIn only 8am-7pm ET; nights are external-ATS backlog only."""
    if LINKEDIN_START_HOUR <= now_et.hour < LINKEDIN_END_HOUR:
        return "day"
    return "night_ats"


def heartbeat_stale(state_dir: Path, stale_seconds: int) -> bool:
    hb = read_json(state_dir / "heartbeat.json")
    if not hb:
        return True
    ts = parse_ts(hb.get("ts"))
    if ts is None:
        return True
    return (datetime.now(timezone.utc) - ts).total_seconds() > stale_seconds


def quota_resume_at(state_dir: Path) -> datetime | None:
    quota = read_json(state_dir / "quota.json")
    if not quota or quota.get("status") != "exhausted":
        return None
    return parse_ts(quota.get("expected_resume_at"))


def run_canary(cfg: dict, live: bool) -> bool:
    cmd = cfg.get("canary_command")
    if not cmd:
        log("canary: none configured, assuming quota restored")
        return True
    log(f"canary: {' '.join(cmd)}")
    if not live:
        log("canary: dry-run, not executed")
        return True
    try:
        result = subprocess.run(cmd, timeout=120, capture_output=True, text=True)
    except (OSError, subprocess.TimeoutExpired) as exc:
        log(f"canary failed to run: {exc}")
        return False
    log(f"canary exit={result.returncode}")
    return result.returncode == 0


def launch(cfg: dict, mode: str, live: bool) -> None:
    cmd = list(cfg["run_command"])
    env = dict(os.environ, JOB_OPS_MODE=mode)
    log(f"launch mode={mode}: {' '.join(cmd)}")
    if not live:
        log("dry-run: not executed (pass --live to launch)")
        return
    subprocess.Popen(cmd, env=env)  # noqa: S603 - operator-configured command


def supervise(cfg: dict, live: bool, once: bool) -> int:
    state_dir = Path(cfg["state_dir"])
    poll = max(10, int(cfg["poll_seconds"]))
    log(f"supervisor start live={live} state_dir={state_dir}")
    while True:
        now_et = datetime.now(ET)
        mode = mode_for(now_et)
        resume_at = quota_resume_at(state_dir)

        if resume_at and resume_at > datetime.now(timezone.utc):
            wait = (resume_at - datetime.now(timezone.utc)).total_seconds()
            log(
                f"quota exhausted; sleeping {int(wait)}s until "
                f"{resume_at.astimezone(ET).isoformat(timespec='seconds')} ET"
            )
            if once:
                return 0
            # Sleep in poll-sized chunks so config/state changes are seen.
            time.sleep(min(wait, poll))
            continue

        if resume_at:
            log("quota reset time reached; running canary")
            if not run_canary(cfg, live):
                log("canary failed; backing off one poll cycle")
                if once:
                    return 1
                time.sleep(poll)
                continue

        if heartbeat_stale(state_dir, int(cfg["stale_heartbeat_seconds"])):
            log(f"heartbeat stale/missing; (re)launching runner mode={mode}")
            launch(cfg, mode, live)
        else:
            log(f"runner alive; mode={mode}")

        if once:
            return 0
        time.sleep(poll)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true",
                        help="actually launch runs (default: dry-run)")
    parser.add_argument("--config", type=Path, default=None,
                        help="path to supervisor.json")
    parser.add_argument("--once", action="store_true",
                        help="single check cycle, then exit (for testing)")
    args = parser.parse_args(argv)
    cfg = load_config(args.config)
    try:
        return supervise(cfg, live=args.live, once=args.once)
    except KeyboardInterrupt:
        log("supervisor stopped")
        return 0


if __name__ == "__main__":
    sys.exit(main())
