import asyncio
import json
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest
from reportlab.pdfgen.canvas import Canvas

from papercrow.home import Home, project
from papercrow.locate import locate
from papercrow.pairing import save_json
from papercrow.source import Attachment, Fixtures, Problem

A = "a" * 32
B = "b" * 32
P = "PARENT01"


def rig(root):
    save_json(root / "context.json", dict(data=str(root), library=1, parent=P, port=55640))
    home = Home(root)
    for uid in (A, B):
        home.grants[uid] = dict(
            id=uid, client="same claim", project=uid[0], delegate=False, write=False, online=False
        )
    source = root / "main.pdf"
    c = Canvas(str(source))
    c.drawString(50, 650, "Abstract. Test powder A and B at 220 rpm and 170 rpm.")
    c.save()
    save_json(
        home.catalog.folder / (P + ".json"),
        dict(
            title="Fiction",
            files=[dict(key="MAIN0001", filename="main.pdf", path=str(source))],
            collections=[],
            date="2026",
        ),
    )
    home.shelf.enqueue(P, "1")
    return home


def invoke(home, uid, name, **kw):
    result = asyncio.run(home.dispatch(uid, dict(op="call", name=name, arguments=kw)))
    if "contents" in result:
        return json.loads(result["contents"][0]["text"])
    return result


def test_live_delivery_follows_connection_not_selection_or_project(tmp_path, monkeypatch):
    h = rig(tmp_path)
    h.shelf.run(P)
    channel, other = "1" * 32, "2" * 32

    def packet(owner=A, session=channel, op="pulse", **data):
        return asyncio.run(h.dispatch(owner, dict(op=op, channel=session, **data)))

    def current(owner=A, session=channel, delivered=True):
        reply = packet(owner, session, "call", name="current", arguments=dict(delivered=delivered))
        return json.loads(reply["contents"][0]["text"])

    send = dict(action="deliver", id=A, channel=channel, parent=P, attachment="MAIN0001")
    with pytest.raises(Problem, match="select_again"):
        h.command(send)
    path = tmp_path / "context.json"
    context = json.loads(path.read_text())
    save_json(path, dict(context, attachment="MAIN0001"))
    with pytest.raises(Problem, match="agent_offline"):
        h.command(send)
    assert packet()["delivery"] is None
    assert current()["status"] == "no_delivery"
    h.command(send)
    first = packet()["delivery"]
    assert set(first) == {"id", "parent", "attachment"}
    assert h.handoffs.active()[0]["notified"] is None
    packet(notified=first["id"])
    assert h.handoffs.active()[0]["notified"] == first["id"]
    save_json(path, dict(context, parent=None))
    assert current(delivered=False)["status"] == "select_one_personal_item"
    received = current()
    assert received["parent"] == P and received["attachment"] == "MAIN0001"
    assert received["connection"] == channel[:5]
    assert received["reader"]["state"] == "off" and not received["write"] and not received["online"]
    assert current(A, other)["status"] == current(B, channel)["status"] == "no_delivery"
    assert len(h.handoffs.active()) == 3
    save_json(path, context)
    h.command(dict(send, attachment=""))
    assert packet()["delivery"]["id"] != first["id"]
    packet(notified=first["id"])
    assert h.handoffs.active()[0]["notified"] is None
    packet(op="close")
    assert current()["status"] == "no_delivery"
    h.command(dict(send, attachment=""))
    monkeypatch.setattr("papercrow.pairing.secret", lambda *a: None)
    monkeypatch.setattr("papercrow.pairing.registration", lambda *a: None)
    h.command(dict(action="revoke", id=A))
    assert packet()["error"] == "revoked"
    assert [a["uid"] for a in h.handoffs.active()] == [B]


def test_stale_connections_and_old_deliveries_expire(monkeypatch):
    from papercrow import handoff

    clock = 0
    monkeypatch.setattr(handoff.time, "monotonic", lambda: clock)
    inbox = handoff.Handoffs()
    inbox.touch(A, B)
    inbox.send(A, B, P, "")
    clock = handoff.LIVE_SECONDS + 1
    assert not inbox.active() and not inbox.touch(A, B)
    with pytest.raises(Problem, match="agent_offline"):
        inbox.send(B, A, P, "")
    inbox.send(A, B, P, "")
    for _ in range(handoff.KEEP_SECONDS // 3 + 1):
        clock += 3
        inbox.touch(A, B)
    assert inbox.active() and not inbox.touch(A, B)


def test_batch_overview_reuses_cards_without_delegation(tmp_path):
    h = rig(tmp_path)
    assert h.shelf.run(P)["state"] == "ready"
    req = dict(papers=[dict(parent=P, attachments=["MAIN0001"])], question="概览")
    response = invoke(h, A, "ask_many", **req)
    assert "旧卡" in response["notes"][0]["via"]
    assert invoke(h, A, "open_note", batch=response["batch"])["evidence"]
    explicit = invoke(h, A, "ask_many", **req, intent="verify")
    assert explicit["notes"][0]["error"] == "model_unavailable"


def test_upgrade_replaces_cover_text_once_without_billing(tmp_path):
    from papercrow.reader import Reading

    h = rig(tmp_path)
    c = Canvas(str(tmp_path / "main.pdf"))
    c.drawString(50, 720, "April 2018 Pages 719-1000, Vol 4, 13 May 2020")
    c.drawString(50, 600, "Accepted manuscripts are provided here. " * 9)
    c.showPage()
    c.drawString(50, 750, "Abstract")
    c.drawString(50, 660, "We investigate the role of interfacial contact.")
    c.drawString(50, 570, "The experiment was performed under 5 MPa.")
    c.save()
    assert h.shelf.run(P)["state"] == "ready"
    with closing(h.nest.connect()) as db, db:
        for table in ("leaves", "cards"):
            db.execute(
                f"""UPDATE {table} SET payload=json_remove(
                json_set(payload,'$.summary.text','Old cover'), '$.excerpt_version')"""
            )

    class NoCall:
        async def complete(self, *args):
            pytest.fail("opening an old excerpt must not invoke the reader")

    assert h.panel()["job"] == "pending"
    assert h.shelf.run(P, Reading(h.nest, NoCall()))["state"] == "ready"
    lead, condition = h.panel()["points"]
    assert lead["text"].startswith("We investigate") and lead["refs"][0]["page"] == 2
    assert "5 MPa" in condition["text"]
    assert h.shelf.next("") is None


def test_project_isolation_and_revoke(monkeypatch):
    with TemporaryDirectory() as tmp:
        root = Path(tmp)
        home = rig(root)
        assert invoke(home, A, "first_page")["page"] == 1
        assert home.shelf.run(P)["state"] == "ready"
        assert "error" not in invoke(home, A, "current")
        assert invoke(home, B, "trace", online=True, ref="1")["error"] == "online_not_authorized"
        assert invoke(home, A, "acquire", doi="10.1234/not-sent")["error"] == "online_not_authorized"
        assert invoke(home, A, "recall", library="groups/1")["error"] == "personal_only"
        assert invoke(home, A, "read", evidence_id="l0.NOTINLIB")["error"] == "staging_not_authorized"
        card = invoke(home, A, "browse", parents=[P], full=True)["items"][0]
        assert "220 rpm" in invoke(home, B, "read", evidence_id=card["summary"]["refs"][0])["text"]
        grant = home.grants[A]
        grant["online"] = True
        assert (
            invoke(home, A, "acquire", doi="10.1234/test", file_to="users/0", confirm_file=True)["error"]
            == "write_not_authorized"
        )
        result = invoke(home, A, "ask", parent=P, question="概览", attachments=["MAIN0001"])
        batch = result["batch"]
        assert invoke(home, B, "open_note", batch=batch)["error"] == "note_not_found"
        record = dict(owner=A, target=B, batch=batch, number=1)
        new = home.command(dict(action="share", **record)).split()[-3]
        assert new != batch
        home.command(dict(action="forget", **record))
        assert invoke(home, A, "open_note", batch=batch)["error"] == "note_not_found"
        assert project(root, A) != project(root, B)
        monkeypatch.setattr("papercrow.pairing.secret", lambda *_: None)
        monkeypatch.setattr("papercrow.pairing.registration", lambda *_: None)
        home.command(dict(action="revoke", id=A))
        assert invoke(home, A, "current")["error"] == "revoked"
        assert invoke(home, B, "open_note", batch=new)["evidence"]
        assert invoke(Home(root), B, "open_note", batch=new)["evidence"]


def test_extract_explicitly_labels_table_projection():
    from papercrow.desk import Desk

    f = Fixtures()
    table = (
        "Table 1. Results\n\n<table>"
        + "".join(
            "<tr><td>" + v + "</td></tr>" for v in ("Samples", "Reference", "Treatment", "Control")
        )
        + "</table>"
    )
    f.items[P] = [Attachment("MAIN0001", "main", "", text=table)]
    desk = Desk(f)
    hit = locate(desk, "users/0", P, "Treatment")["hits"][0]
    assert hit["omitted_rows"] == 2 and "Reference" not in hit["text"]
    assert "Reference" in desk.read(evidence_id=hit["id"])["text"]
    assert "omitted_rows" not in locate(desk, "users/0", P, "Treatment", detail="passage")["hits"][0]


def test_call_registers_only_requested_schema_and_rechecks_grant(tmp_path):
    home = rig(tmp_path)
    home.grants[A]["write"] = True

    def catalog(uid, name=None):
        server = home.tools(uid, requested_tool=name)
        return {tool.name: tool.model_dump() for tool in asyncio.run(server.list_tools())}

    full = catalog(A)
    assert {"inspect", "current", "remember", "propose_note"} <= full.keys()
    for name, schema in full.items():
        assert catalog(A, name) == {name: schema}
    assert catalog(A, "inspect_item") == {}
    assert catalog(B, "propose_note") == {}
    home.replace_grant(A, dict(home.grants[A], write=False))
    assert catalog(A, "propose_note") == {}
    assert catalog(A) == catalog(B)


def test_unpaired_and_independent_writes():
    with TemporaryDirectory() as tmp:
        home = rig(Path(tmp))
        assert invoke(home, "same claim", "current")["error"] == "revoked"
        assert "propose_note" not in {t.name for t in asyncio.run(home.tools(B).list_tools())}
        home.grants[A]["write"] = True
        assert (
            invoke(home, A, "propose_note", parent=P, text="Study me")["status"]
            == "awaiting_human_confirmation"
        )
        assert home.panel()["drafts"][0]["text"] == "Study me"
        assert not list(home.root.glob("zotero.sqlite"))
        with pytest.raises(Problem):
            project(home.root, "../legacy")


def test_two_clients_wait_for_one_card_and_share_no_private_bytes():
    from papercrow.reader import MockReader, Reading

    class Counter(MockReader):
        calls = 0

        async def complete(self, messages):
            self.calls += 1
            await asyncio.sleep(0.12)
            return await super().complete(messages)

    async def simultaneous(home, model):
        packet = dict(op="call", name="browse", arguments=dict(parents=[P], full=True))
        r1, r2, worker = await asyncio.gather(
            home.dispatch(A, packet),
            home.dispatch(B, packet),
            asyncio.to_thread(home.shelf.run, P, Reading(home.nest, model)),
        )
        assert worker["state"] == "ready" and model.calls == 1
        assert r1 == r2 and json.loads(r1["contents"][0]["text"])["items"][0]["model"] == "mock"

    with TemporaryDirectory() as tmp:
        home = rig(Path(tmp))
        asyncio.run(simultaneous(home, Counter()))
        # Sharing one entry must never expose adjacent papers in the original batch.
        note = invoke(home, A, "ask", parent=P, question="概览", attachments=["MAIN0001"])
        from contextlib import closing

        with closing(home.notes(A).connect()) as db, db:
            db.execute("""INSERT INTO notes SELECT batch,2,created,
                           json_set(payload,'$.short.text','private thought') FROM notes WHERE number=1""")
        new = home.command(
            dict(action="share", owner=A, target=B, batch=note["batch"], number=1)
        ).split()[-3]
        assert invoke(home, B, "open_note", batch=new, number=2)["error"] == "note_not_found"
        assert b"private thought" not in project(home.root, B).read_bytes()


def test_panel_checks_pdf_once_per_render_and_rejects_changed_bytes(monkeypatch, tmp_path):
    from papercrow import nest

    h = rig(tmp_path)
    h.shelf.run(P)
    reads = []
    fingerprint = nest.fingerprint

    def counted(item):
        reads.append(item.key)
        return fingerprint(item)

    monkeypatch.setattr(nest, "fingerprint", counted)
    assert h.panel()["points"][0]["refs"][0]["page"] == 1
    assert reads == ["MAIN0001"]
    path = tmp_path / "main.pdf"
    path.write_bytes(path.read_bytes() + b"\n% changed\n")
    panel = h.panel()
    assert panel["card_error"] == "card_stale" and "points" not in panel
    assert panel["files"][0]["state"] == "evidence_changed"


def test_panel_rejects_cache_replaced_during_render(monkeypatch, tmp_path):
    h = rig(tmp_path)
    h.shelf.run(P)
    originals = h.nest.originals

    def replaced(*args):
        items = originals(*args)
        with closing(h.nest.connect()) as db, db:
            db.execute("UPDATE files SET object=? WHERE parent=?", ("0" * 64, P))
        return items

    monkeypatch.setattr(h.nest, "originals", replaced)
    panel = h.panel()
    assert panel["card_error"] == "card_stale" and "points" not in panel


def test_one_time_card_update_and_evidence(monkeypatch, tmp_path):
    from papercrow.reader import MockReader, Reading
    from papercrow.shelf import LIB

    h = rig(tmp_path)
    h.shelf.run(P)
    monkeypatch.setattr("papercrow.home.stored", lambda s: "test")
    panel = h.panel()
    assert panel["points"][0]["refs"][0]["page"] == 1
    scope = {f["key"]: [f["role"], f["stamp"]] for f in panel["files"]}
    req = dict(action="make_card", parent=P, confirm=True, scope=scope)
    with pytest.raises(Problem, match="key_required"):
        h.command(req)
    h.settings["reader"] = True
    with pytest.raises(Problem, match="select_again"):
        h.command(dict(req, scope={}))
    h.command(req)
    with pytest.raises(Problem, match="card_pending"):
        h.command(req)
    assert h.shelf.run(P, Reading(h.nest, MockReader()), confirmed=h.manual.pop(P))["state"] == "ready"
    assert h.panel()["model"] == "mock"
    assert h.settings["auto"] is False
    original = h.nest.card(LIB, P)
    h.command(req)
    assert h.shelf.run(P, confirmed=h.manual.pop(P))["state"] == "retry"
    assert h.nest.card(LIB, P) == original
    h.command(req)

    class Fail(MockReader):
        async def complete(self, messages):
            raise Problem("model_unauthorized")

    assert h.shelf.run(P, Reading(h.nest, Fail()), confirmed=h.manual.pop(P))["state"] == "retry"
    assert h.nest.card(LIB, P) == original
    assert "reader_failed" in h.panel()["trouble"].values()
    h.command(req)
    (tmp_path / "main.pdf").write_bytes((tmp_path / "main.pdf").read_bytes() + b"  ")
    assert (
        h.shelf.run(P, Reading(h.nest, MockReader()), confirmed=h.manual.pop(P))["errors"]["MAIN0001"]
        == "evidence_changed"
    )


def test_credentials_only_over_pipe(monkeypatch):
    from io import BytesIO

    from papercrow import credentials

    saved = {}
    monkeypatch.setattr(credentials, "save", lambda service, value: saved.update({service: value}))
    for bad in (b"", b"two\nlines", b"a" * 1025):
        with pytest.raises(ValueError):
            credentials.key_input("deepseek", BytesIO(bad))
    assert saved == {}
    credentials.key_input("deepseek", BytesIO(b"test-only"))
    assert saved == {"deepseek": "test-only"}


def test_registration_readback_and_conflict(monkeypatch, tmp_path):
    from papercrow import pairing

    for client in pairing.paths():
        target = tmp_path / client
        monkeypatch.setattr(pairing, "paths", lambda: {client: target})
        grant = dict(client=client, id=A)
        pairing.registration(tmp_path, grant)
        original = target.read_bytes()
        with pytest.raises(Problem, match="existing_registration"):
            pairing.registration(tmp_path, grant)
        assert target.read_bytes() == original
        pairing.registration(tmp_path, grant, True)
        assert b"papercrow.bridge" not in target.read_bytes()


def test_other_agent_exports_local_stdio_only_and_revokes(tmp_path, monkeypatch):
    from papercrow import pairing

    h = rig(tmp_path)
    credentials = []
    monkeypatch.setattr(pairing, "secret", lambda uid, action: credentials.append((uid, action)))
    monkeypatch.setattr(pairing, "paths", lambda: pytest.fail("No client file access"))
    req = dict(action="pair", client="other", agent="Research assistant", project="Lab", local=True)
    for bad in [dict(local=False), dict(agent="  "), dict(agent="a\nb")]:
        with pytest.raises(Problem, match="local_consent_required"):
            h.command(req | bad)
    assert not credentials
    h.command(req)
    with pytest.raises(Problem, match="already_paired"):
        h.command(req)
    h.command(req | dict(project="Independent"))
    (uid, _), (other, _) = credentials
    h = Home(tmp_path)
    for key in (uid, other):
        grant = h.grants[key]
        assert not any(grant[k] for k in ("delegate", "online", "write"))
        path = tmp_path / "connections" / f"pc-{grant['code']}.json"
        assert json.loads(path.read_text("utf8")) == {
            "mcpServers": {
                "papercrow": {
                    "command": str(tmp_path / "app/python.exe"),
                    "args": ["-I", "-m", "papercrow.bridge", str(tmp_path), key],
                }
            }
        }
    assert invoke(h, uid, "current")["project"] == "Lab"
    h.command(dict(action="revoke", id=uid))
    assert credentials[-1] == (uid, "delete")
    assert list((tmp_path / "connections").glob("*.json")) == [path]
    assert invoke(h, uid, "current")["error"] == "revoked"
    assert invoke(h, other, "current")["project"] == "Independent"


def test_limits_on_existing_and_new_delegations(tmp_path, monkeypatch):
    h = rig(tmp_path)
    monkeypatch.setattr("papercrow.home.stored", lambda _: "fixture")
    monkeypatch.setattr("papercrow.pairing.secret", lambda *a: None)
    h.command(dict(action="settings", options=dict(parser="embedded", reader=True, auto=False)))
    h.grants[A]["delegate"] = True
    advanced = dict(action="advanced", options=dict(max_chars=24000, timeout=95))
    h.command(advanced)
    assert h.reader(True).max_chars == 24000 and h.reader(True).timeout == 95
    assert h.desk(A).reader.max_chars == 12000
    assert not h.desk(B).reader.model
    update = dict(action="approve_limit", id=A, confirm=True, max_chars=24000)
    for bad in [dict(id=B), dict(confirm=False), dict(max_chars=60000)]:
        with pytest.raises(Problem, match="check_budget"):
            h.command(update | bad)
    h.command(update)
    assert h.desk(A).reader.can_select("users/0")
    assert not h.desk(A).reader.can_select("groups/1")
    assert invoke(h, A, "reader_status")["max_chars"] == 24000
    assert invoke(h, A, "ask", question="Verify")["error"] == "explicit_selection_required"
    pair = dict(action="pair", client="other", agent="Lab", project="Group", local=True, delegate=True)
    with pytest.raises(Problem, match="check_budget"):
        h.command(pair)
    h.command(pair | dict(max_chars=24000))
    restored = Home(tmp_path)
    (uid,) = restored.grants.keys() - {A, B}
    assert restored.desk(uid).reader.max_chars == restored.desk(A).reader.max_chars == 24000
    assert restored.desk(uid).reader.timeout == 95
    restored.command(dict(action="advanced", options=dict(max_chars=2000, timeout=15)))
    assert restored.desk(A).reader.max_chars == restored.desk(uid).reader.max_chars == 2000
    assert restored.desk(A).reader.can_select("users/0")


def test_compatible_target_requires_its_own_approval_and_key(tmp_path, monkeypatch):
    from papercrow.providers import DEEPSEEK, compatible_target, service

    h = rig(tmp_path)
    h.shelf.run(P)
    custom = compatible_target("https://models.example/v1", "lab/reader")
    keys = {"deepseek": "old", "mineru": "parser"}
    monkeypatch.setattr("papercrow.home.stored", lambda name: keys.get(name, ""))
    h.grants[A]["delegate"] = True  # RC6 grant, before explicit target fields.
    options = dict(parser="embedded", reader=True, auto=False, target=custom)
    with pytest.raises(Problem, match="key_required"):
        h.command(dict(action="settings", options=options))
    keys[service(custom)] = "fixture-credential"
    with pytest.raises(Problem, match="model_config_invalid"):
        h.command(dict(action="settings", options=options | dict(target=custom | dict(key="blocked"))))
    with pytest.raises(Problem, match="confirm_auto"):
        h.command(dict(action="settings", options=options | dict(auto=True)))
    h.command(dict(action="settings", options=options))
    assert not h.desk(A).reader.model
    assert not h.reader(True, automatic=True).model
    approve = dict(action="approve_limit", id=A, confirm=True, max_chars=12000)
    with pytest.raises(Problem, match="check_target"):
        h.command(approve)
    h.command(approve | dict(target=custom))
    h = Home(tmp_path)
    reader = h.desk(A).reader
    assert reader.model.key == "fixture-credential"
    assert reader.can_select("users/0") and not reader.can_select("groups/1")
    assert reader.status()["recipient"] == "models.example"
    assert not h.desk(B).reader.model
    assert all("fixture-credential" not in f.read_text() for f in tmp_path.glob("*.json"))
    reader.model.model = "different"
    assert not reader.can_select("users/0")
    scope = {f["key"]: [f["role"], f["stamp"]] for f in h.panel()["files"]}
    manual = dict(action="make_card", parent=P, scope=scope, confirm=True)
    with pytest.raises(Problem, match="check_target"):
        h.command(manual)
    h.command(manual | dict(target=custom))
    new_model = compatible_target(custom["base_url"], "different")
    h.command(dict(action="settings", options=options | dict(target=new_model)))
    assert h.settings["profiles"] == [new_model, custom]
    assert not h.desk(A).reader.model
    assert not h.reader(True, target=h.manual_targets[P]).model
    h.command(dict(action="settings", options=options | dict(target=DEEPSEEK)))
    assert not h.desk(A).reader.model
    h.command(dict(action="settings", options=options))
    assert h.desk(A).reader.can_select("users/0")


def test_inventory_only_exposes_personal_processing_flags(tmp_path):
    from papercrow.notes import Notes
    from papercrow.shelf import LIB

    h = rig(tmp_path)
    h.shelf.run(P)
    with closing(h.nest.connect()) as db, db:
        db.execute("UPDATE files SET backend='cloud'")
        db.execute("UPDATE leaves SET payload=json_set(payload,'$.model','example-model')")
        db.execute("INSERT INTO files VALUES('groups/9','PRIVATE1','PRIVATE2','','','plugin')")
        db.execute("INSERT INTO files VALUES(?,?,?,?,?,?)", (LIB, P, "EXTRA001", "", "", "embedded"))
        db.execute("INSERT INTO files VALUES(?,?,?,?,?,?)", (LIB, P, "EXTRA002", "", "", "plugin"))
        db.execute(
            "UPDATE jobs SET state='retry',details=?",
            (json.dumps(dict(errors={"EXTRA001": "reader_failed"}, trace="sensitive")),),
        )
        jobs = db.execute("SELECT count(*) FROM jobs").fetchone()[0]
    with closing(Notes(h.desk(A)).connect()) as db, db:
        for i, (status, mode, calls, lib) in enumerate(
            [
                ("partial", "chat", 1, LIB),
                ("error", "chat", 1, LIB),
                ("partial", "card", 0, LIB),
                ("complete", "chat", 1, "local/0"),
            ]
        ):
            record = dict(
                library=lib,
                parent=f"PARENT1{i}",
                audit=dict(question="sensitive"),
                note=dict(status=status, usage=dict(reader=mode, calls=calls)),
            )
            db.execute("INSERT INTO notes VALUES('a',?,'today',?)", (i, json.dumps(record)))
    h.command(dict(action="inventory", session="lab"))
    raw = (tmp_path / "inventory.json").read_text()
    view = json.loads(raw)
    assert view["session"] == "lab" and not view["incomplete"]
    assert set(view["papers"]) == {P, "PARENT10"}
    assert view["papers"]["PARENT10"]["flags"] == ["ai"]
    assert view["papers"][P] == dict(
        flags=["attention"],
        issue="reader",
        roles={"MAIN0001": "main"},
        files={"MAIN0001": ["mineru", "ai"], "EXTRA001": ["local", "attention"], "EXTRA002": ["mineru"]},
    )
    assert all(word not in raw for word in ["example-model", "sensitive", "Fiction", A])
    assert h.nest.one("SELECT count(*) FROM jobs", ())[0] == jobs


def test_advanced_settings_validate_and_pin_manual_approval(tmp_path, monkeypatch):
    h = rig(tmp_path)
    monkeypatch.setattr("papercrow.home.stored", lambda _: "fixture")
    h.shelf.run(P)
    h.command(
        dict(
            action="settings", options=dict(parser="embedded", reader=True, auto=True), confirm_auto=True
        )
    )
    opts = dict(max_chars=60000, timeout=300, openurl="https://library.example/openurl")
    for bad in [
        dict(max_chars=1999),
        dict(max_chars=60001),
        dict(timeout=14),
        dict(timeout=301),
        dict(max_chars=6000.5),
        dict(timeout=True),
        dict(openurl="file:///nosuch"),
    ]:
        with pytest.raises(Problem, match="invalid_limits|invalid_resolver"):
            h.command(dict(action="advanced", options=opts | bad, confirm_auto=True))
    with pytest.raises(Problem, match="confirm_auto"):
        h.command(dict(action="advanced", options=opts))
    scope = {f["key"]: [f["role"], f["stamp"]] for f in h.panel()["files"]}
    req = dict(action="make_card", parent=P, scope=scope, confirm=True, max_chars=12000)
    h.command(req)
    h.command(dict(action="advanced", options=opts, confirm_auto=True))
    assert h.reader(True, h.manual_limits[P]).max_chars == 12000
    with pytest.raises(Problem, match="check_budget"):
        h.command(req)
    restarted = Home(tmp_path)
    assert restarted.settings["openurl"] == opts["openurl"]
    assert restarted.reader(True).max_chars == 60000
    assert not restarted.manual_limits


def test_mineru_requires_one_version_and_does_not_depend_on_other_plugins(monkeypatch, tmp_path):
    from papercrow import parsers
    from papercrow.shelf import LIB

    h = rig(tmp_path)
    opts = dict(parser="mineru", reader=False, auto=False)
    monkeypatch.setattr("papercrow.home.stored", lambda s: "")
    with pytest.raises(Problem, match="mineru_key_required"):
        h.command(dict(action="settings", options=opts))
    monkeypatch.setattr("papercrow.home.stored", lambda s: "fixture")
    h.command(dict(action="settings", options=opts))
    monkeypatch.setattr(h.nest.plugin, "load", lambda *a: pytest.fail("plugin lookup"))
    calls = []

    def simulate(file, work, timeout, *, managed):
        assert managed
        calls.append(file.read_bytes())
        assert file.name == "input.pdf"
        (work / "full.md").write_text("Abstract. A fictional cloud extraction about two samples.")

    monkeypatch.setattr(parsers, "cloud", simulate)
    assert h.shelf.run(P)["state"] == "ready" and not calls
    f = h.panel()["files"][0]
    request = dict(
        action="parse_pdf", parent=P, file=f["key"], role=f["role"], stamp=f["stamp"], confirm=True
    )
    for bad in (dict(confirm=False), dict(stamp="old"), dict(role="translation"), dict(file="OTHER001")):
        with pytest.raises(Problem, match="select_again"):
            h.command(dict(request, **bad))
    h.command(request)
    assert h.shelf.run(P, upload=h.uploads.pop(P))["state"] == "ready"
    assert calls == [(tmp_path / "main.pdf").read_bytes()]
    assert h.panel()["files"][0]["backend"] == "cloud"
    assert "fictional cloud" in h.nest.card(LIB, P)["summary"]["text"]
    h.command(dict(action="retry", parent=P, revision="2"))
    assert h.shelf.run(P)["state"] == "ready"
    assert len(calls) == 1
    h.command(request)
    (tmp_path / "main.pdf").write_bytes(calls[0] + b"  ")
    assert h.shelf.run(P, upload=h.uploads.pop(P))["error"] == "mineru_failed"
    assert len(calls) == 1


def test_windows_atomic_save_retries_busy_file(tmp_path, monkeypatch):
    import os

    original = os.replace
    attempts = []

    def replace(a, b):
        attempts.append(1)
        if len(attempts) < 3:
            raise PermissionError()
        original(a, b)

    monkeypatch.setattr(os, "replace", replace)
    save_json(tmp_path / "state.json", {"ok": True})
    assert len(attempts) == 3 and json.loads((tmp_path / "state.json").read_text()) == {"ok": True}


def test_stale_commands_cannot_pair_after_restart(monkeypatch, tmp_path):
    import time
    from threading import Thread

    h = rig(tmp_path)
    monkeypatch.setattr(h, "listen", lambda: None)
    monkeypatch.setattr(h, "work", lambda: None)
    root = h.root

    def beat(closed):
        save_json(root / "context.json", dict(data=str(root), library=1, session="new", closed=closed))

    beat(False)
    for idx, packet in enumerate(
        [{}, {"session": "old", "expires": time.time() + 20}, {"session": "new", "expires": 1}]
    ):
        save_json(root / "commands" / f"{idx}.json", dict(action="pair", **packet))
    watch = Thread(target=h.watch, daemon=True)
    watch.start()
    try:
        for _ in range(50):
            if (root / "view.json").exists():
                break
            time.sleep(0.05)
        view = json.loads((root / "view.json").read_text("utf8"))
        assert len(view["receipts"]) == 3
        assert all(not reply["ok"] and "过期" in reply["message"] for reply in view["receipts"].values())
    finally:
        beat(True)
        watch.join(3)


def test_mineru_upload_protocol_uses_only_confirmed_file(tmp_path, monkeypatch):
    from io import BytesIO
    from zipfile import ZipFile

    import httpx

    from papercrow import parsers

    pdf = tmp_path / "private-paper.pdf"
    pdf.write_bytes(b"fictional file")
    archive = BytesIO()
    with ZipFile(archive, "w") as output:
        output.writestr("job/full.md", "A fictional result.")
    sent = []

    def handle(req):
        sent.append(req.method)
        if req.url.host == "mineru.net":
            assert req.headers["authorization"] == "Bearer test"
            if req.method == "POST":
                assert req.url.path == "/api/v4/file-urls/batch"
                assert json.loads(req.content)["files"] == [{"name": "input.pdf"}]
                return httpx.Response(
                    200,
                    json={
                        "code": 0,
                        "data": {"batch_id": "test", "file_urls": ["https://files.invalid/upload"]},
                    },
                )
            assert req.url.path == "/api/v4/extract-results/batch/test"
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "extract_result": [
                            {"state": "done", "full_zip_url": "https://files.invalid/result"}
                        ]
                    },
                },
            )
        assert "authorization" not in req.headers and req.url.host == "files.invalid"
        if req.method == "PUT":
            assert req.content == pdf.read_bytes()
            return httpx.Response(200)
        return httpx.Response(200, content=archive.getvalue())

    client = httpx.Client
    monkeypatch.setattr(parsers, "stored", lambda name: "test")
    monkeypatch.setattr(
        parsers.httpx, "Client", lambda **kw: client(transport=httpx.MockTransport(handle), **kw)
    )
    parsers.cloud(pdf, tmp_path, 5, managed=True)
    assert sent == ["POST", "PUT", "GET", "GET"]
    assert (tmp_path / "full.md").read_text() == "A fictional result."


def test_mineru_and_card_permissions_persist_separately(monkeypatch, tmp_path):
    h = rig(tmp_path)
    monkeypatch.setattr("papercrow.home.stored", lambda s: "fixture")
    assert h.shelf.run(P)["state"] == "ready"
    f = h.panel()["files"][0]
    upload = dict(
        action="parse_pdf",
        parent=P,
        file=f["key"],
        role=f["role"],
        stamp=f["stamp"],
        confirm=True,
        preauthorized=True,
    )
    opts = dict(parser="mineru", reader=True, auto=False, max_chars=12000)
    h.command(dict(action="settings", options=dict(opts, manual_cards=True)))
    with pytest.raises(Problem, match="select_again"):
        h.command(upload)
    h.command(dict(action="settings", options=dict(opts, mineru_upload=True)))
    h = Home(tmp_path)
    assert h.settings["mineru_upload"] and not h.settings["manual_cards"] and not h.uploads
    with pytest.raises(Problem, match="check_budget"):
        h.command(dict(action="make_card", parent=P, confirm=True, preauthorized=True))
    with pytest.raises(Problem, match="select_again"):
        h.command(dict(upload, stamp="old"))
    h.command(upload)
    assert h.uploads == {P: {f["key"]: f["stamp"]}}
    h.command(dict(action="settings", options=dict(opts, parser="embedded", mineru_upload=True)))
    assert not Home(tmp_path).settings["mineru_upload"]
    with pytest.raises(Problem, match="select_again"):
        h.command(upload)


def test_once_consumes_only_on_model_call_and_remember_is_project_local(tmp_path, monkeypatch):
    h = rig(tmp_path)
    calls = []

    async def complete(self, messages):
        calls.append(messages)
        return json.dumps(
            dict(
                answer="A and B compared.",
                findings=[dict(text="A and B compared.", kind="observation", evidence_ids=["e1"])],
            )
        ), {}

    monkeypatch.setattr("papercrow.home.stored", lambda s: "fixture")
    monkeypatch.setattr("papercrow.model.ChatReader.complete", complete)
    h.shelf.run(P)
    h.command(dict(action="settings", options=dict(parser="embedded", reader=True, auto=False)))
    a = dict(parent=P, attachments=["MAIN0001"])
    req = dict(question="Compare powder conditions", use_card=False)
    grant = dict(
        action="manage_reader",
        id=A,
        mode="once",
        confirm=True,
        target=h.settings["target"],
        max_chars=12000,
    )
    h.command(grant)
    stale = h.desk(A).reader
    assert invoke(h, B, "ask", **a, **req)["notes"][0]["reason"] == "connection_local_only"
    assert not h.panel()["records"]
    invoke(h, A, "ask", **a, question="概览")
    assert not calls and invoke(h, A, "reader_status")["delegation"] == "once"
    batch = invoke(h, A, "ask_many", papers=[a], **req)["batch"]
    assert len(calls) == 1 and not Home(tmp_path).grants[A]["delegate"]
    with pytest.raises(Problem, match="delegation_changed"):
        stale.before_call()
    eid = invoke(h, A, "open_note", batch=batch)["evidence"][0]["id"]
    memo = dict(parent=P, question="Which powder?", text="Compare A to B.", evidence_ids=[eid])
    assert invoke(h, A, "remember", **memo)["error"] == "confirmation_required"
    assert (
        invoke(h, A, "remember", **dict(memo, parent="WRONG001"), confirmed=True)["error"]
        == "invalid_evidence"
    )
    saved = invoke(h, A, "remember", **memo, confirmed=True)["batch"]
    assert invoke(h, A, "open_note", batch=saved)["evidence"][0]["id"] == eid
    assert "error" in invoke(h, B, "open_note", batch=saved)
    assert h.panel()["records"][0]["question"] == memo["question"]
    assert len(calls) == 1
    h.command(dict(grant, mode="always"))
    h = Home(tmp_path)
    invoke(h, A, "ask", **a, **req)
    assert len(calls) == 2 and invoke(h, A, "reader_status")["delegation"] == "always"
    h.command(dict(grant, mode="off"))
    assert invoke(h, A, "reader_status")["delegation"] == "off"


def test_all_finding_sources_survive_short_answer_selection(tmp_path):
    from papercrow.evidence import Document
    from papercrow.nest import versions
    from papercrow.notes import Notes
    from papercrow.shelf import LIB

    h = rig(tmp_path)
    c = Canvas(str(tmp_path / "main.pdf"))
    for title in [
        "Abstract. At 40 C, the powder was prepared at 220 rpm.",
        "At 100 C, the powder was prepared at 170 rpm.",
    ]:
        c.drawString(40, 690, title)
        c.showPage()
    c.save()
    h.shelf.run(P)
    doc = Document(LIB, P, h.nest.originals(LIB, P)[0])
    ids = [b.eid for b in doc.blocks]
    assert len(ids) == 2
    notes = Notes(h.desk(A))
    batch = notes.save(
        [
            dict(
                library=LIB,
                parent=P,
                identities=versions([doc]),
                question="Which conditions?",
                open_ids=ids[:1],
                short=dict(n=1, via="check", text="first"),
                note=dict(
                    status="complete",
                    findings=[
                        dict(text="first", evidence_ids=ids[:1]),
                        dict(text="second", evidence_ids=ids[1:]),
                    ],
                ),
                review=[dict(index=1, reason="numeric_group_unconfirmed")],
            )
        ]
    )["batch"]
    record = h.panel()["records"][0]
    assert [pt["refs"][0]["page"] for pt in record["detail"]] == [1, 2]
    assert record["detail"][1]["review"]
    assert [b["id"] for b in notes.open(batch)["evidence"]] == ids
