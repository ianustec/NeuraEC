"""IMAP uids belong to one folder: lookups outside it go by Message-ID, errors are raised."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from neuraec.adapters.imap import ImapAdapter


class _Server:
    """Folders of {uid: (message_id, flags)}. Enough of imap-tools for the adapter."""

    def __init__(self, folders):
        self.folders = folders
        self.current = "INBOX"
        self.fail = False
        self.moves = []
        self.folder = SimpleNamespace(set=self._set, list=self._list, exists=lambda n: n in self.folders, create=None)
        self.client = SimpleNamespace(uid=self._uid)

    def _check(self):
        if self.fail:
            raise ConnectionError("connection reset")

    def _set(self, name, readonly=False):
        self._check()
        if name not in self.folders:
            raise RuntimeError("no such folder")
        self.current = name

    def _list(self):
        self._check()
        return [SimpleNamespace(name=n, flags=()) for n in self.folders]

    def _msg(self, uid, mid, flags):
        return SimpleNamespace(
            uid=uid, headers={"message-id": (mid,)}, to_values=(), cc_values=(), from_values=(),
            to=(), cc=(), from_="a@b.it", date=None, subject=f"s{uid}", text="body", html="",
            attachments=(), flags=flags,
        )

    def fetch(self, criteria=None, uid_list=None, **_kw):
        self._check()
        box = self.folders[self.current]
        for uid in uid_list if uid_list is not None else list(box):
            if uid in box:
                yield self._msg(uid, *box[uid])

    def _uid(self, command, _range, _what):
        self._check()
        data = []
        for uid, (mid, _flags) in self.folders[self.current].items():
            data.append((f"1 (UID {uid} BODY[HEADER.FIELDS (MESSAGE-ID)] {{40}}".encode(), f"Message-ID: {mid}\r\n\r\n".encode()))
            data.append(b")")
        return "OK", data

    def move(self, uid, dest):
        self.moves.append((self.current, uid, dest))
        mid, flags = self.folders[self.current].pop(uid)
        self.folders[dest][str(900 + len(self.moves))] = (mid, flags)


def _adapter(server):
    return ImapAdapter("h", "u", "p", client=server)


def test_status_finds_moved_mail_by_message_id_not_by_uid():
    # uid 7 in INBOX was moved; in the priority folder uid 7 is another message
    server = _Server({
        "INBOX": {},
        "INBOX.Neura-P1": {"7": ("<other@x>", ()), "31": ("<mine@x>", ("\\Seen",))},
    })
    found = _adapter(server).fetch_status(["7"], message_ids={"7": "<mine@x>"})
    assert found["7"].message_id == "<mine@x>"
    assert found["7"].folder == "INBOX.Neura-P1"
    assert found["7"].is_seen


def test_status_does_not_trust_a_uid_with_another_message_id():
    server = _Server({"INBOX": {"7": ("<other@x>", ())}})
    assert _adapter(server).fetch_status(["7"], message_ids={"7": "<mine@x>"}) == {}


def test_status_raises_on_a_dropped_connection():
    server = _Server({"INBOX": {"7": ("<mine@x>", ())}})
    server.fail = True
    with pytest.raises(ConnectionError):
        _adapter(server).fetch_status(["7"], message_ids={"7": "<mine@x>"})


def test_write_label_moves_the_right_message_when_the_uid_is_elsewhere():
    server = _Server({
        "INBOX": {},
        "INBOX.Neura-P1": {"7": ("<other@x>", ()), "31": ("<mine@x>", ())},
        "INBOX.Neura-P2": {},
    })
    adapter = _adapter(server)
    adapter._index["7"] = ("INBOX", "<mine@x>")
    adapter.write_label("7", "INBOX.Neura-P2")
    assert server.moves == [("INBOX.Neura-P1", "31", "INBOX.Neura-P2")]
    assert "7" in server.folders["INBOX.Neura-P1"]  # the other message stayed
