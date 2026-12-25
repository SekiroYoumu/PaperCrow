"""A host may cache its first tools/list for the rest of the session."""

import asyncio

import pytest

from bench.xpi import tool_catalog
from papercrow import bridge
from papercrow.home import Home
from papercrow.pairing import save_json

UID = "a" * 32


@pytest.fixture
def catalog(tmp_path, monkeypatch):
    path = tmp_path / "tool-catalog.json"
    path.write_bytes(asyncio.run(tool_catalog()))
    monkeypatch.setattr(bridge, "CATALOG", path)
    monkeypatch.setattr(bridge, "secret", lambda uid: b"paired")
    return path


@pytest.mark.parametrize("online", [False, True])
@pytest.mark.parametrize("write", [False, True])
def test_before_first_launch_matches_live_tools(tmp_path, online, write, catalog):
    grant = dict(id=UID, project="private-project", delegate=True, online=online, write=write)
    save_json(tmp_path / "grants.json", {UID: grant})
    offline = bridge.offline_tools(tmp_path, UID)
    names = {tool.name for tool in offline}
    assert {"first_page", "reader_status", "current", "ask_many"} <= names
    assert ("acquire" in names) == online
    assert ("propose_note" in names) == write

    save_json(tmp_path / "context.json", dict(data=str(tmp_path), library=1))
    live = asyncio.run(Home(tmp_path).dispatch(UID, dict(op="list")))
    assert [t.model_dump(mode="json", exclude_none=True) for t in offline] == live["tools"]
    for private in (UID, grant["project"], str(tmp_path), "0" * 32):
        assert private not in catalog.read_text("utf8")


def test_offline_tools_require_pairing_and_valid_catalog(tmp_path, catalog, monkeypatch):
    path = tmp_path / "grants.json"
    grant = dict(id=UID, online=True, write=True)
    for invalid in ({}, dict(grant, id="b" * 32), dict(grant, write="false")):
        save_json(path, {UID: invalid})
        assert not bridge.offline_tools(tmp_path, UID)
    save_json(path, {})
    assert not bridge.offline_tools(tmp_path, UID)
    save_json(path, {UID: grant})
    with monkeypatch.context() as patch:
        patch.setattr(bridge, "secret", lambda uid: None)
        assert not bridge.offline_tools(tmp_path, UID)
    catalog.write_bytes(b"{")
    assert not bridge.offline_tools(tmp_path, UID)
    catalog.unlink()
    assert not bridge.offline_tools(tmp_path, UID)
