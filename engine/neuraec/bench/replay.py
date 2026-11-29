"""Replay bench on a real mailbox (§10.4): the registry in time order, with today's code.

Offline and read-only. Every prediction in the registry is made again with the state
built from the observations that came before it; every observation is written with
learn.write_observation, as observe does. The features come from the user's exemplars
or, for newer rows, from the registry itself.

Ground truth, from what the user did:
  moved to another priority → the folder it was moved to (a correction)
  read and left, replied    → the rank it was left in (a confirmation)
  expired or ignored        → never opened: a false alarm if predicted most urgent
Rows closed as a folder rename (relabeled) teach nothing.
"""

from __future__ import annotations

import json
import sqlite3
import tempfile
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np

from neuraec.classifier import Classifier
from neuraec.combine import combine
from neuraec.constants import CONF_PER_SENDER_WEEK, IGNORED_AFTER_DAYS
from neuraec.encoder import FakeEncoder
from neuraec.learn import write_observation
from neuraec.ordinal import argmax_rank
from neuraec.records import EmailRecord, MailboxConfig
from neuraec.registry import Registry
from neuraec.state import UserState


def _ts(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def _iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


@dataclass
class ReplayReport:
    mailbox_id: str
    n_predictions: int = 0
    counts: Counter = field(default_factory=Counter)
    recorded: Counter = field(default_factory=Counter)

    def lines(self) -> list[str]:
        out = [f"mailbox {self.mailbox_id}: {self.n_predictions} predictions replayed"]
        for name, c in (("as it ran", self.recorded), ("today's code", self.counts)):
            urgent = c["urgent"]
            out.append(
                f"  {name:13} corrections fixed {c['corr_ok']}/{c['corr']}"
                f" · confirmations kept {c['conf_ok']}/{c['conf']}"
                f" · urgent found {c['urgent_ok']}/{urgent}"
                f" · never opened but urgent {c['ignored_urgent']}/{c['ignored']}"
            )
        return out


def _features(row: dict, exemplars: dict) -> tuple[np.ndarray, np.ndarray, np.ndarray] | None:
    if row.get("e") is not None and row.get("s") and row.get("r"):
        return (
            np.frombuffer(row["e"], dtype=np.float32).copy(),
            np.asarray(json.loads(row["s"]), dtype=np.float32),
            np.asarray(json.loads(row["r"]), dtype=np.float32),
        )
    return exemplars.get(row["uid"])


def _truth(row: dict) -> tuple[str, int | None]:
    action, status = row.get("user_action"), row.get("status")
    pred, final = row.get("pred_rank"), row.get("final_rank")
    if action in ("moved", "manual") and final is not None and final != pred:
        return "corr", int(final)
    if action in ("read_unmoved", "replied") and final is not None:
        return "conf", int(final)
    if action == "ignored" or status == "expired":
        return "ignored", None
    return "none", None


def _observations(row: dict, N: int) -> list[tuple[str, int, str]]:
    """(when, rank, source) the engine learns from this row."""
    kind, rank = _truth(row)
    action = row.get("user_action")
    if kind == "corr":
        return [(row["resolved_at"], rank, "manual" if action == "manual" else "corr")]
    if kind == "conf":
        return [(row["resolved_at"], rank, "replied" if action == "replied" else "conf")]
    if kind == "ignored":
        when = _ts(row["written_at"]) + timedelta(days=IGNORED_AFTER_DAYS)
        pred = int(row["pred_rank"])
        demoted = min(pred + 1, N - 1) if pred == 0 else pred
        return [(_iso(when), demoted, "ignored")]
    return []


def replay(registry_path: Path, user_root: Path, mailbox: MailboxConfig) -> ReplayReport:
    db = sqlite3.connect(f"file:{registry_path}?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    rows = [dict(r) for r in db.execute("SELECT * FROM predictions")]
    db.close()

    exemplars: dict[str, tuple[np.ndarray, np.ndarray, np.ndarray]] = {}
    jsonl, npy = user_root / "memory.jsonl", user_root / "memory.npy"
    if jsonl.exists() and npy.exists():
        vectors = np.load(npy)
        for i, line in enumerate(jsonl.read_text(encoding="utf-8").splitlines()):
            if line.strip() and i < len(vectors):
                item = json.loads(line)
                exemplars[item["uid"]] = (
                    vectors[i],
                    np.asarray(item["s"], dtype=np.float32),
                    np.asarray(item["r"], dtype=np.float32),
                )

    N = mailbox.N
    state = UserState(Path(tempfile.mkdtemp(prefix="neura-replay-")), user_id="replay", N=N, order=mailbox.order)
    reg = Registry(":memory:")
    clf = Classifier(mailbox, state, FakeEncoder(), reg)

    events: list[tuple[str, int, dict, tuple | None]] = []
    for row in rows:
        events.append((row["written_at"], 0, row, None))
        if row.get("resolved_at"):
            events.append((row["resolved_at"], 1, row, None))
        for when, rank, source in _observations(row, N):
            if when:
                events.append((when, 2, row, (rank, source)))
    events.sort(key=lambda ev: (ev[0], ev[1]))

    report = ReplayReport(mailbox.mailbox_id)
    weak: dict[tuple[str, str], list[datetime]] = {}
    for when, what, row, obs in events:
        now = _ts(when)
        uid = row["uid"]
        rec = EmailRecord(
            uid=uid,
            message_id=row.get("message_id") or "",
            thread_id=row.get("thread_key") or None,
            from_addr=row.get("from_addr") or "",
            received_at=_ts(row["received_at"]) if row.get("received_at") else now,
        )
        feats = _features(row, exemplars)
        if what == 0:
            if feats is not None:
                e, s, r = feats
                rank = argmax_rank(combine(clf.parts(rec, e, s, r, now), N))
                report.n_predictions += 1
                kind, truth = _truth(row)
                for c, guess in ((report.counts, rank), (report.recorded, int(row["pred_rank"]))):
                    if kind == "corr":
                        c["corr"] += 1
                        c["corr_ok"] += guess == truth
                    elif kind == "conf":
                        c["conf"] += 1
                        c["conf_ok"] += guess == truth
                    elif kind == "ignored":
                        c["ignored"] += 1
                        c["ignored_urgent"] += guess == 0
                    if truth == 0:
                        c["urgent"] += 1
                        c["urgent_ok"] += guess == 0
            reg.insert_prediction(
                uid=uid,
                message_id=rec.message_id,
                thread_key=row.get("thread_key") or "",
                from_addr=rec.from_addr,
                received_at=rec.received_at,
                e_hash="",
                pred_rank=int(row["pred_rank"]),
                pred_u=0.0,
                pred_conf=float(row.get("pred_conf") or 0.0),
                stage=row.get("stage") or "",
                model_version="replay",
                written_label=row.get("written_label") or "",
                written_at=now,
            )
        elif what == 1:
            status = row.get("status") or "resolved"
            if status != "open":
                reg.resolve(
                    uid,
                    user_action=row.get("user_action") or "none",
                    final_rank=row.get("final_rank"),
                    status=status,
                    now=now,
                )
        elif feats is not None:
            rank, source = obs
            if source in ("conf", "ignored"):
                key = (source, rec.from_addr)
                recent = [t for t in weak.get(key, []) if (now - t).total_seconds() <= 7 * 86400]
                if len(recent) >= CONF_PER_SENDER_WEEK:
                    continue
                weak[key] = recent + [now]
            e, s, r = feats
            write_observation(state, rec, int(rank), source, now=now, e=e, s=s, r=r)
    return report


def replay_mailbox(data_root: Path, mailbox: MailboxConfig) -> ReplayReport:
    data_root = Path(data_root)
    return replay(
        data_root / "mailboxes" / mailbox.mailbox_id / "pred.sqlite",
        data_root / "users" / mailbox.user_id,
        mailbox,
    )
