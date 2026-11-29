"""Signals and repairs measured on real mailboxes (2026-11): ignored mail, kind prior,
state repair, N alignment, features in the registry, replay bench."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pytest

from neuraec.adapters.fake import FakeAdapter
from neuraec.bench.synthetic import mailbox, make_email
from neuraec.classifier import Classifier
from neuraec.constants import CONF_PRIOR, IGNORED_AFTER_DAYS
from neuraec.cycle import build_classifier
from neuraec.estimators import prior_estimate
from neuraec.features import delivery_kind, relazione, struttura
from neuraec.learn import observe
from neuraec.maintenance import prepare_state
from neuraec.nightly import nightly, predict_unseen
from neuraec.registry import Registry
from neuraec.state import UserState

T0 = datetime(2026, 10, 1, 9, 0, tzinfo=timezone.utc)


def _clf(tmp_path: Path, encoder, N: int = 4) -> Classifier:
    mb = mailbox("u", N=N)
    state = UserState(tmp_path / "u", user_id="u", N=N, order=mb.order, encoder_name=encoder.name)
    return Classifier(mb, state, encoder, Registry(tmp_path / "pred.sqlite"))


def _unread(uid: str, kind: str = "newsletter", **kw):
    rec = make_email(uid, kind, **kw)
    rec.is_seen = False
    rec.folder = "INBOX"
    return rec


def test_delivery_kind_first_match_wins():
    mb = mailbox("u")
    news = make_email("n", "newsletter", user_id="u")
    assert delivery_kind(struttura(news, mb), relazione(news, mb, {})) == "bulk"
    direct = make_email("d", "invoice", user_id="u")
    assert delivery_kind(struttura(direct, mb), relazione(direct, mb, {})) == "direct"
    assert delivery_kind(struttura(direct, mb), relazione(direct, mb, {direct.from_addr: 2})) == "wrote_to"


def test_prediction_stores_features_in_registry(tmp_path, encoder):
    clf = _clf(tmp_path, encoder)
    adapter = FakeAdapter([_unread("1", user_id="u")])
    predict_unseen(clf.mailbox, adapter, clf, now=T0)
    e, s, r = clf.registry.features("1")
    assert e.shape == (encoder.dim,)
    assert s.shape == (11,) and r.shape == (3,)
    assert np.allclose(e, clf.encode_record(adapter.messages["1"]))


def test_mail_left_unread_is_learned_once_as_ignored_and_stays_open(tmp_path, encoder):
    clf = _clf(tmp_path, encoder)
    adapter = FakeAdapter([_unread("1", user_id="u")])
    pred = predict_unseen(clf.mailbox, adapter, clf, now=T0)[0][1]

    nightly(clf.mailbox, adapter, clf, now=T0 + timedelta(days=2))
    assert clf.state.get("1") is None  # too early

    later = T0 + timedelta(days=IGNORED_AFTER_DAYS, hours=1)
    report = nightly(clf.mailbox, adapter, clf, now=later)
    item = clf.state.get("1")
    assert report.n_ignored == 1
    assert item["source"] == "ignored"
    expected = min(pred.rank + 1, clf.state.N - 1) if pred.rank == 0 else pred.rank
    assert item["rank"] == expected
    row = clf.registry.get("1")
    assert row["status"] == "open" and row["user_action"] == "ignored"

    # once only
    assert nightly(clf.mailbox, adapter, clf, now=later + timedelta(days=1)).n_ignored == 0

    # the user reads it later: the confirmation closes the row and replaces the exemplar
    adapter.messages["1"].is_seen = True
    nightly(clf.mailbox, adapter, clf, now=later + timedelta(days=2))
    assert clf.registry.get("1")["user_action"] == "read_unmoved"
    assert clf.state.get("1")["source"] == "conf"


def test_nightly_keeps_rows_open_when_the_provider_fails(tmp_path, encoder):
    clf = _clf(tmp_path, encoder)
    adapter = FakeAdapter([_unread("1", user_id="u")])
    predict_unseen(clf.mailbox, adapter, clf, now=T0)

    def broken(*_a, **_k):
        raise ConnectionError("network down")

    adapter.fetch_status = broken  # type: ignore[method-assign]
    report = nightly(clf.mailbox, adapter, clf, now=T0 + timedelta(days=2))
    assert "network down" in report.kpi["error"]
    assert clf.registry.get("1")["status"] == "open"


def test_kind_prior_learns_where_a_kind_of_mail_ends_up(tmp_path, encoder):
    clf = _clf(tmp_path, encoder)
    mb, state = clf.mailbox, clf.state
    for i in range(12):
        rec = make_email(f"n{i}", "newsletter", user_id="u", from_addr=f"news{i}@x{i}.example")
        observe(clf, rec, 3, "ignored" if i % 2 else "conf", now=T0 + timedelta(hours=i))
    for i in range(4):
        rec = make_email(f"d{i}", "invoice", user_id="u", from_addr=f"boss{i}@cliente.example")
        observe(clf, rec, 0, "corr", now=T0 + timedelta(hours=20 + i))

    fresh = make_email("new", "newsletter", user_id="u", from_addr="never@seen.example")
    s, r = struttura(fresh, mb), relazione(fresh, mb, state.replied_to)
    sim = np.zeros(3, dtype=np.float32)
    p, c = prior_estimate(s, r, sim, state, T0 + timedelta(days=1))
    assert int(np.argmax(p)) == 3
    assert c > CONF_PRIOR

    direct = make_email("new2", "invoice", user_id="u", from_addr="other@cliente2.example")
    p2, _ = prior_estimate(struttura(direct, mb), relazione(direct, mb, {}), sim, state, T0 + timedelta(days=1))
    assert int(np.argmax(p2)) == 0


def _write_fake_correction(clf, uid: str, rank: int, when: datetime) -> None:
    rec = make_email(uid, "other", user_id="u", from_addr="colleague@azienda.it")
    clf.registry.insert_prediction(
        uid=uid, message_id=rec.message_id, thread_key=rec.thread_key, from_addr=rec.from_addr,
        received_at=when, e_hash="", pred_rank=rank, pred_u=0.5, pred_conf=0.1, stage="prior",
        model_version="old", written_label=clf.mailbox.label_for_rank(rank), written_at=when,
    )
    # the old engine recorded a folder rename as the user's move to the same priority
    observe(clf, rec, rank, "corr", now=when)


def test_repair_drops_folder_renames_from_the_state_and_runs_once(tmp_path, encoder):
    data = tmp_path / "data"
    mb = mailbox("u", N=4)
    clf = build_classifier(mb, encoder, data)
    for i in range(5):
        _write_fake_correction(clf, f"f{i}", 2, T0 + timedelta(minutes=i))
    real = make_email("real", "invoice", user_id="u", from_addr="client@x.example")
    clf.registry.insert_prediction(
        uid="real", message_id=real.message_id, thread_key=real.thread_key, from_addr=real.from_addr,
        received_at=T0, e_hash="", pred_rank=2, pred_u=0.5, pred_conf=0.4, stage="sender",
        model_version="old", written_label=mb.label_for_rank(2), written_at=T0,
    )
    observe(clf, real, 0, "corr", now=T0 + timedelta(hours=1))
    clf.state.repairs.remove(f"relabeled:{mb.mailbox_id}")  # as a state written by the old engine
    clf.state.save()

    again = build_classifier(mb, encoder, data)
    assert {it["uid"] for it in again.state.items} == {"real"}
    assert again.state.n_corr == 1
    assert again.state.sender_mass("colleague@azienda.it", T0) is None
    assert again.registry.get("f0")["user_action"] == "relabeled"
    assert again.registry.get("real")["user_action"] == "moved"
    backups = list((data / "backups").iterdir())
    assert len(backups) == 1 and (backups[0] / "memory.jsonl").exists() and (backups[0] / "pred.sqlite").exists()

    assert prepare_state(mb, again.state, again.registry, data) == []


def test_state_follows_the_mailbox_number_of_priorities(tmp_path, encoder):
    data = tmp_path / "data"
    four = mailbox("u", N=4)
    clf = build_classifier(four, encoder, data)
    observe(clf, make_email("a", "invoice", user_id="u"), 3, "corr", now=T0)
    clf.registry.insert_prediction(
        uid="open1", message_id="<o@x>", thread_key="<o@x>", from_addr="a@b.it", received_at=T0, e_hash="",
        pred_rank=1, pred_u=0.5, pred_conf=0.3, stage="prior", model_version="old",
        written_label=four.label_for_rank(1), written_at=T0,
    )

    three = mailbox("u", N=3)
    clf3 = build_classifier(three, encoder, data)
    assert clf3.state.N == 3
    assert clf3.state.get("a")["rank"] == 2
    assert clf3.registry.get("open1")["status"] == "expired"
    assert three.label_for_rank(3) == three.label_for_rank(2)  # never a folder outside the mailbox


def test_replay_bench_runs_on_a_registry(tmp_path, encoder):
    from neuraec.bench.replay import replay_mailbox

    data = tmp_path / "data"
    mb = mailbox("u", N=4)
    clf = build_classifier(mb, encoder, data)
    adapter = FakeAdapter([_unread(str(i), user_id="u", from_addr=f"n{i}@promo.example") for i in range(4)])
    predict_unseen(mb, adapter, clf, now=T0)
    adapter.messages["0"].folder = mb.label_for_rank(0)
    from neuraec.nightly import observe_moves

    observe_moves(mb, adapter, clf, now=T0 + timedelta(hours=1))
    report = replay_mailbox(data, mb)
    assert report.n_predictions == 4
    assert report.counts["corr"] == report.recorded["corr"]
    assert any("today's code" in line for line in report.lines())


def test_backfill_learns_old_unread_mail_once(tmp_path, encoder):
    from neuraec.maintenance import backfill_ignored

    data = tmp_path / "data"
    mb = mailbox("u", N=4)
    clf = build_classifier(mb, encoder, data)
    adapter = FakeAdapter([_unread(str(i), user_id="u", from_addr=f"n{i}@promo.example") for i in range(3)])
    predict_unseen(mb, adapter, clf, now=T0)
    adapter.messages["2"].is_seen = True  # read: not ignored

    now = T0 + timedelta(days=20)
    assert backfill_ignored(mb, adapter, clf, now=now) == 2
    for uid in ("0", "1"):
        item = clf.state.get(uid)
        assert item["source"] == "ignored"
        assert item["ts"].startswith((T0 + timedelta(days=IGNORED_AFTER_DAYS)).date().isoformat())
        assert clf.registry.get(uid)["user_action"] == "ignored"
    assert clf.state.get("2") is None
    assert backfill_ignored(mb, adapter, clf, now=now) == 0  # once
    assert clf.state.senders["kind:*"].n == 2
