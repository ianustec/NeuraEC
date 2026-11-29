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

from datetime import timedelta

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


# Rows that the user never acted on: their mail can still be "never opened".
_UNTOUCHED = {None, "deleted", "none", "relabeled"}


def _backfill_key(mailbox_id: str) -> str:
    return f"ignored-backfill:{mailbox_id}"


def backfill_ignored(
    mailbox: MailboxConfig,
    adapter,
    clf,
    *,
    now: datetime | None = None,
    say: Callable[[str], None] | None = None,
) -> int:
    """Once per mailbox: learn as "ignored" the mail it classified that is still unread
    in a priority folder, IGNORED_AFTER_DAYS after it was written.

    The repair removes the old ballast; without this the only signal that says "not
    urgent" would start from zero, and a clean state drifts toward everything urgent.
    Each observation is dated when the nightly step would have made it, so decay and
    the weekly cap per sender work as in normal use. Raises on a provider error: the
    next cycle tries again.
    """
    from neuraec.adapters.parse import canonical_message_id
    from neuraec.adapters.base import label_names
    from neuraec.constants import IGNORED_AFTER_DAYS
    from neuraec.learn import observe

    state, registry = clf.state, clf.registry
    key = _backfill_key(mailbox.mailbox_id)
    if registry is None or key in state.repairs:
        return 0
    now = now or utcnow()
    cutoff = now - timedelta(days=IGNORED_AFTER_DAYS)
    rows: dict[str, dict] = {}
    for row in registry.rows():
        if row.get("user_action") not in _UNTOUCHED or row.get("status") == "frozen":
            continue
        written = row.get("written_at")
        if not written or datetime.fromisoformat(written.replace("Z", "+00:00")) > cutoff:
            continue
        mid = canonical_message_id(row.get("message_id") or "")
        if mid:
            rows[mid] = row
    found = []
    supported = True
    for folder in label_names(mailbox.labels):
        recs = adapter.fetch_unread_by_message_id(folder, set(rows))
        if recs is None:
            supported = False
            break
        for rec in recs:
            row = rows.get(canonical_message_id(rec.message_id))
            rank = mailbox.rank_for_label(folder)
            if row is None or rank is None:
                continue
            when = min(datetime.fromisoformat(row["written_at"].replace("Z", "+00:00")) + timedelta(days=IGNORED_AFTER_DAYS), now)
            found.append((when, row, rec, int(rank)))
    n = 0
    if supported:
        for when, row, rec, rank in sorted(found, key=lambda item: item[0]):
            rec.uid = row["uid"]  # the registry's uid, never the one of the current folder
            learned_rank = min(rank + 1, state.N - 1) if rank == 0 else rank
            if observe(clf, rec, learned_rank, "ignored", now=when, persist=False):
                n += 1
    state.repairs.append(key)
    state.save()
    if say is not None and supported:
        say(f"mailbox {mailbox.mailbox_id}: learned {n} mails left unread as ignored ({len(found)} found)")
    return n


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
