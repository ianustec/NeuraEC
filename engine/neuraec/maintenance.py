"""One-off repairs of a user's state, run when the classifier is built.

Each repair is recorded in state.repairs and runs once. Before the first change,
the user's directory and the mailbox registry are copied to data/backups/.
"""

from __future__ import annotations

import shutil
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Callable

from neuraec.records import MailboxConfig, utcnow
from neuraec.registry import Registry
from neuraec.state import CORR_SOURCES, UserState

KIND_MASSES = "kind-masses"


def _relabel_key(mailbox_id: str) -> str:
    return f"relabeled:{mailbox_id}"


def backup(state: UserState, registry: Registry | None, data_root: Path, mailbox_id: str, now: datetime) -> Path:
    stamp = now.strftime("%Y%m%dT%H%M%SZ")
    dest = Path(data_root) / "backups" / f"{stamp}-{mailbox_id}"
    dest.mkdir(parents=True, exist_ok=True)
    for name in ("state.json", "memory.npy", "memory.jsonl", "senders.json", "replied.json"):
        src = state.root / name
        if src.exists():
            shutil.copy2(src, dest / name)
    if registry is not None:
        out = sqlite3.connect(str(dest / "pred.sqlite"))
        try:
            registry._conn.backup(out)
        finally:
            out.close()
    return dest


def fake_corrections(registry: Registry) -> list[dict]:
    """Rows closed as a move to the same priority: a folder rename, not the user.

    Before the rename fix they became exemplars with weight 1.0 and the user's
    real corrections could not outvote them.
    """
    return [
        row
        for row in registry.rows()
        if row.get("user_action") == "moved"
        and row.get("pred_rank") is not None
        and row.get("final_rank") is not None
        and int(row["pred_rank"]) == int(row["final_rank"])
    ]


def mismatched_exemplars(state: UserState, registry: Registry) -> set[str]:
    """Exemplars whose Message-ID is not the one predicted under that uid.

    The old IMAP lookup searched a uid in every folder and could read another message.
    """
    from neuraec.adapters.parse import canonical_message_id

    bad: set[str] = set()
    for item in state.items:
        row = registry.get(item["uid"])
        if row is None:
            continue
        a = canonical_message_id(item.get("message_id") or "")
        b = canonical_message_id(row.get("message_id") or "")
        if a and b and a != b:
            bad.add(item["uid"])
    return bad


def prepare_state(
    mailbox: MailboxConfig,
    state: UserState,
    registry: Registry | None,
    data_root: Path,
    *,
    now: datetime | None = None,
    say: Callable[[str], None] | None = None,
) -> list[str]:
    """Bring a state in line with its mailbox and with the current learning rules.

    Returns what was done, one line each.
    """
    now = now or utcnow()
    done: list[str] = []
    backed_up: Path | None = None

    def ensure_backup() -> None:
        nonlocal backed_up
        if backed_up is None:
            backed_up = backup(state, registry, data_root, mailbox.mailbox_id, now)
            done.append(f"backup in {backed_up}")

    if state.order != mailbox.order:
        state.order = mailbox.order
        done.append(f"order set to {mailbox.order}")

    if state.N != mailbox.N:
        ensure_backup()
        old = state.N
        state.remap_to_n(mailbox.N)
        expired = registry.expire_all_open(now=now) if registry is not None else 0
        state.repairs.append(f"remap:{old}->{mailbox.N}")
        done.append(f"priorities {old} → {mailbox.N}: exemplars remapped, {expired} open rows expired")

    rebuild = False
    if registry is not None and _relabel_key(mailbox.mailbox_id) not in state.repairs:
        fake = fake_corrections(registry)
        bad = mismatched_exemplars(state, registry)
        drop = {row["uid"] for row in fake if (state.get(row["uid"]) or {}).get("source") in CORR_SOURCES} | bad
        if fake or drop:
            ensure_backup()
            removed = state.remove_exemplars(drop)
            for row in fake:
                registry._conn.execute(
                    "UPDATE predictions SET user_action = 'relabeled', status = 'resolved' WHERE uid = ?",
                    (row["uid"],),
                )
            registry._conn.commit()
            state.n_corr = sum(1 for it in state.items if it.get("source") in CORR_SOURCES)
            rebuild = True
            done.append(
                f"removed {removed} exemplars that were not the user's ({len(fake)} folder renames, "
                f"{len(bad)} read from another message)"
            )
        state.repairs.append(_relabel_key(mailbox.mailbox_id))

    if KIND_MASSES not in state.repairs:
        rebuild = True
        state.repairs.append(KIND_MASSES)
        done.append("rank masses per kind of mail built from the exemplars")

    if rebuild:
        state.rebuild_masses()
    if done:
        state.save()
        if say is not None:
            for line in done:
                say(f"mailbox {mailbox.mailbox_id}: {line}")
    return done
