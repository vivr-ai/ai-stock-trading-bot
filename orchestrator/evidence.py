"""Structured evidence: one JSON file per scenario on the orchestrator volume,
also emitted to stdout in fixed-size chunks so the Claude reporter task can
read it from the service logs (Railway keeps logs 7 days on this plan) and
transcribe it into the claude.ai results doc. No secrets: account ids are
masked; order ids are not secret.
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from typing import Callable, Optional

CHUNK = 3000


def file_sink(directory: str, batch_id: str, emit: Callable[[str], None] = print,
              dir_fd: Optional[int] = None) -> Callable[[dict], None]:
    """dir_fd (Stage 1a): `directory` is a bare name under the validated state directory
    descriptor; it is created there if missing and opened with O_NOFOLLOW."""
    if dir_fd is None:
        os.makedirs(directory, exist_ok=True)
        ev_fd = None
    else:
        if "/" in directory:
            raise ValueError("with dir_fd the evidence directory must be a bare name")
        try:
            os.mkdir(directory, 0o700, dir_fd=dir_fd)
        except FileExistsError:
            pass
        ev_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=dir_fd)

    def sink(ev: dict) -> None:
        ev = dict(ev, batch_id=batch_id, written_at=datetime.now(timezone.utc).isoformat())
        name = f"{batch_id}-{ev.get('scenario', 'x')}-{ev.get('outcome', 'NA')}.json"
        text = json.dumps(ev, sort_keys=True, default=str, indent=1)
        if ev_fd is None:
            path = os.path.join(directory, name)
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                f.write(text)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, path)
        else:
            tfd = os.open(name + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW | os.O_CLOEXEC,
                          0o600, dir_fd=ev_fd)
            with os.fdopen(tfd, "w", encoding="utf-8") as f:
                f.write(text)
                f.flush()
                os.fsync(f.fileno())
            os.replace(name + ".tmp", name, src_dir_fd=ev_fd, dst_dir_fd=ev_fd)
            os.fsync(ev_fd)
        compact = json.dumps(ev, sort_keys=True, default=str, separators=(",", ":"))
        parts = [compact[i:i + CHUNK] for i in range(0, len(compact), CHUNK)] or [""]
        for n, p in enumerate(parts, 1):
            emit(f"ORCH_EVIDENCE {batch_id}/{ev.get('scenario')} {n}/{len(parts)} {p}")
    return sink


def markdown_summary(ev: dict) -> str:
    lines = [f"## {ev.get('scenario')} — {ev.get('outcome')}",
             f"- Request `{ev.get('request')}`, faults `{ev.get('faults') or 'none'}`, activated {ev.get('activated_at')}",
             f"- Protection gap (Alpaca): {(ev.get('broker') or {}).get('gap_s')} s", "",
             "| Criterion | Status | Evidence |", "|---|---|---|"]
    for cid, r in sorted((ev.get("criteria") or {}).items()):
        lines.append(f"| {cid} | {r['status']} | {r['evidence']} |")
    for lim in ev.get("limitations") or []:
        lines.append(f"\n> Limitation: {lim}")
    return "\n".join(lines)
