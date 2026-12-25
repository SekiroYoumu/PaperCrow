import asyncio
from tempfile import TemporaryDirectory

from papercrow.reader import Note, conflicting_summary
from papercrow.server import configure


def test_summary_check():
    note = Note(
        answer="已有0.1 C循环，未给倍率数据。",
        findings=[dict(kind="observation", text="0.1 C保持94.25%", evidence_ids=["e1"])],
    )
    assert conflicting_summary(note)
    note.answer = "给出0.1 C下的容量保持率。"
    assert not conflicting_summary(note)


def test_snapshot_and_card_scope():
    with TemporaryDirectory() as folder:
        config = dict(nest=dict(root=folder))
        desk = configure(config)
        status = asyncio.run(desk.source.sync("users/0", "POSITIVE", desk.reader))
        assert status["state"] == "ready"
        new = configure(config)
        shot = new.source.browse("users/0", ["POSITIVE"], snapshot=True)
        assert shot["freshness"] == "last_sync_unchecked"
        assert new.source.browse("users/0", saved=True, snapshot=True) == shot
        new.source.source.items["POSITIVE"].pop()
        assert new.source.browse("users/0", ["POSITIVE"])["items"][0]["error"] == "card_stale"
        assert new.source.browse("users/0", ["POSITIVE"], snapshot=True) == shot
        assert asyncio.run(new.source.sync("users/0", "POSITIVE", new.reader))["usage"]["calls"] == 1
