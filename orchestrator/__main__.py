"""CLI.  python -m orchestrator <command>

  validate  --manifest FILE [--approved-sha256 HEX]   validate + print the hash (no network)
  run       --manifest FILE --approved-sha256 HEX      one cron run (Phase 3+ only; refuses
                                                       unless ORCH_LIVE=1 is set)
  init-volume --root PATH --confirm-root PATH        ATTENDED, one-time: initialise an EMPTY mounted
                                                       volume (state dir + sentinel); prints the
                                                       volume id to set as ORCH_VOLUME_ID
  run       --manifest FILE [--approved-sha256 HEX] --dry-run
                                                       read-only report: manifest + hash, config
                                                       names, schedule, plan, run state; never
                                                       writes anything, ignores ORCH_LIVE

Phase 2: nothing here is deployed; 'run' is wired for Phase 3 and refuses to
start without ORCH_LIVE=1 (and without every required variable).
"""
from __future__ import annotations

import argparse
import logging
import os
import sys

from . import manifest as mf

REQUIRED = ("RAILWAY_TOKEN", "ORCH_STAGING_PROJECT_ID", "ORCH_STAGING_ENV_ID", "ORCH_BOT_SERVICE_ID",
            "ALPACA_API_KEY", "ALPACA_SECRET_KEY", "DATABASE_URL_READONLY", "ORCH_STATE_DIR",
            "ORCH_VOLUME_ROOT", "ORCH_VOLUME_ID")
STAGING_PROJECT_ID = "19062fd5-a8e4-474f-9df7-f5828b6db59b"     # hard guard; production is 465228b8-...


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="orchestrator")
    sub = p.add_subparsers(dest="cmd", required=True)
    v = sub.add_parser("validate")
    v.add_argument("--manifest", required=True)
    v.add_argument("--approved-sha256")
    r = sub.add_parser("run")
    r.add_argument("--manifest", required=True)
    r.add_argument("--approved-sha256")
    r.add_argument("--dry-run", action="store_true")
    iv = sub.add_parser("init-volume")
    iv.add_argument("--root", required=True)
    iv.add_argument("--confirm-root", required=True)
    a = p.parse_args(argv)
    if a.cmd == "init-volume":
        return _init_volume(a.root, a.confirm_root)
    text = open(a.manifest, encoding="utf-8").read()
    if a.cmd == "validate":
        m = mf.load(text, a.approved_sha256)
        print(f"OK batch={m.batch_id} sha256={m.sha256} scenarios={mf.scenario_list(m)}")
        return 0
    if a.dry_run:
        return _dry_run(text, a.approved_sha256)
    if not a.approved_sha256:
        print("REFUSED: --approved-sha256 is required")
        return 2
    return _run(text, a.approved_sha256)


def _init_volume(root: str, confirm: str) -> int:
    from .volume import StorageError, init_volume
    try:
        vid = init_volume(root, confirm)
    except StorageError as exc:
        print(f"REFUSED: {exc}; nothing was changed")
        return 3
    print(f"OK volume initialised at {root}. Set ORCH_VOLUME_ID={vid} and ORCH_STATE_DIR={root}/state")
    return 0


def _dry_run(text: str, sha) -> int:
    """Phase 3A: no adapters are built here (no credentials are used); guards and preflight
    are exercised only by tests with safe fixtures. Reads the run-state file if present."""
    import json as _json
    from .dryrun import dry_run
    state_dir = os.environ.get("ORCH_STATE_DIR")
    path = None
    try:
        from . import manifest as _mf
        bid = _mf.load(text, None).batch_id
        path = os.path.join(state_dir, f"{bid}.jsonl") if state_dir else None
    except Exception:  # noqa: BLE001 - reported by dry_run itself
        pass
    rep = dry_run(text, sha, dict(os.environ), adapters=None, state_path=path)
    rep["storage"] = _storage_report()
    print(_json.dumps(rep, indent=1, default=str))
    return 0 if rep["ok"] else 1


def _storage_report() -> dict:
    """Read-only: runs the storage guard (opens directories read-only, writes nothing)."""
    from .volume import StorageError, verify_state_storage
    try:
        s = verify_state_storage(os.environ.get("ORCH_VOLUME_ROOT", ""), os.environ.get("ORCH_VOLUME_ID", ""),
                                 os.environ.get("ORCH_STATE_DIR", ""))
    except StorageError as exc:
        return {"ok": False, "step": exc.step, "detail": exc.detail}
    try:
        return {"ok": True, **s.info}
    finally:
        s.close()


def _run(text: str, sha: str) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s | %(message)s")
    if os.environ.get("ORCH_LIVE") != "1":
        print("REFUSED: ORCH_LIVE=1 is not set (Phase 2 build: not authorised to run)")
        return 2
    missing = [k for k in REQUIRED if not os.environ.get(k)]
    if missing:
        print(f"REFUSED: missing variables {missing}")
        return 2
    if os.environ["ORCH_STAGING_PROJECT_ID"] != STAGING_PROJECT_ID:
        print("REFUSED: not the staging project")
        return 2
    from .alpaca_ro import AlpacaReadOnly
    from .db_ro import StagingDbReader
    from .engine import Deps
    from .evidence import file_sink
    from .notify import Notifier
    from .railway_api import RailwayStaging, Target
    from .runner import run_locked

    m = mf.load(text, sha)
    state_dir = os.environ["ORCH_STATE_DIR"]

    def build_deps(state, lock):
        # Called by run_locked ONLY after the process lock is held and the run state is read.
        return Deps(
            alpaca=AlpacaReadOnly(os.environ["ALPACA_API_KEY"], os.environ["ALPACA_SECRET_KEY"], m.account_suffix),
            db=StagingDbReader(os.environ["DATABASE_URL_READONLY"]),
            railway=RailwayStaging(os.environ["RAILWAY_TOKEN"],
                                   Target(os.environ["ORCH_STAGING_PROJECT_ID"], os.environ["ORCH_STAGING_ENV_ID"],
                                          os.environ["ORCH_BOT_SERVICE_ID"]), STAGING_PROJECT_ID),
            notifier=Notifier(os.environ.get("TELEGRAM_BOT_TOKEN", ""), os.environ.get("TELEGRAM_CHAT_ID", ""),
                              os.environ.get("HEALTHCHECK_ORCH_URL", ""),
                              enabled=os.environ.get("ORCH_NOTIFY") == "1"),
            state=state,
            sleep=__import__("time").sleep,
            evidence_sink=file_sink("evidence", m.batch_id, dir_fd=state.dir_fd),
            lock=lock,
        )

    def fatal_notify(what):
        from .notify import CRITICAL, Message
        n = Notifier(os.environ.get("TELEGRAM_BOT_TOKEN", ""), os.environ.get("TELEGRAM_CHAT_ID", ""),
                     os.environ.get("HEALTHCHECK_ORCH_URL", ""), enabled=os.environ.get("ORCH_NOTIFY") == "1")
        return n.critical(Message(CRITICAL, m.batch_id, "-", what, False, "not checked",
                                  "Review the orchestrator volume and staging controls now", "run-state log"))

    def emergency_notify(what):
        from .notify import CRITICAL, Message
        n = Notifier(os.environ.get("TELEGRAM_BOT_TOKEN", ""), os.environ.get("TELEGRAM_CHAT_ID", ""),
                     os.environ.get("HEALTHCHECK_ORCH_URL", ""), enabled=os.environ.get("ORCH_NOTIFY") == "1")
        return n.critical(Message(CRITICAL, m.batch_id, "-", f"UNJOURNALLED EMERGENCY ALERT: {what}", False,
                                  "not checked (no adapter is used when storage fails)",
                                  "Check the orchestrator volume, the staging controls and the broker now",
                                  "none - storage unavailable"))

    def storage_check():
        from .volume import verify_state_storage
        return verify_state_storage(os.environ["ORCH_VOLUME_ROOT"], os.environ["ORCH_VOLUME_ID"], state_dir)

    code, status = run_locked(storage_check, m, build_deps, fatal_notify=fatal_notify,
                              emergency_notify=emergency_notify)
    print(status)
    return code


if __name__ == "__main__":
    sys.exit(main())
