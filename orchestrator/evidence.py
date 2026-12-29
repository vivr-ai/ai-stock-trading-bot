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
from typing import Callable

CHUNK = 3000


def file_sink(directory: str, batch_id: str, emit: Callable[[str], None] = print) -> Callable[[dict], None]:
    os.makedirs(directory, exist_ok=True)

    def sink(ev: dict) -> None:
        ev = dict(ev, batch_id=batch_id, written_at=datetime.now(timezone.utc).isoformat())
        name = f"{batch_id}-{ev.get('scenario', 'x')}-{ev.get('outcome', 'NA')}.json"
        path = os.path.join(directory, name)
        tmp = path + ".tmp"
        text = json.dumps(ev, sort_keys=True, default=str, indent=1)
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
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
