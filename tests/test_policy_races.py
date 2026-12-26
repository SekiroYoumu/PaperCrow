"""Force worker/catalog interleavings without timers, credentials or a live model."""

import asyncio
import json
import sqlite3
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import pytest
from reportlab.pdfgen.canvas import Canvas

from papercrow import attachment_roles, parsers
from papercrow.home import Home
from papercrow.inventory import inventory
from papercrow.pairing import save_json
from papercrow.reader import MockReader, compact
from papercrow.recall import recall

PARENT = "PARENT01"
MAIN = "MAIN0001"
OPTIONS = dict(parser="embedded", reader=True, existing="demand", incoming="cards", max_chars=12000)


@pytest.fixture
def calls(tmp_path, monkeypatch):
    save_json(tmp_path / "context.json", dict(data=str(tmp_path), library=1, session="lab"))
    sent = []

    async def complete(self, messages):
        sent.append(messages[1]["content"])
        return await MockReader().complete(messages)

    monkeypatch.setattr("papercrow.home.stored", lambda _: "fictional")
    monkeypatch.setattr("papercrow.home.ChatReader.complete", complete)
    return sent


@pytest.fixture
def home(tmp_path, calls):
    h = Home(tmp_path)
    h.command(dict(action="settings", options=OPTIONS.copy(), confirm_auto=True))
    return h


def article(root, text="Powder flow was measured at a fixed torque."):
    path = root / "fiction.pdf"
    c = Canvas(str(path))
    c.drawString(40, 680, "Abstract. " + text)
    c.save()
    stamp = [path.stat().st_size, path.stat().st_mtime_ns // 1_000_000]
    return dict(key=MAIN, filename=path.name, title="Main article", path=str(path), stamp=stamp)


def publish(root, file, cohort="incoming"):
    path = root / "catalog" / (PARENT + ".json")
    path.parent.mkdir(exist_ok=True)
    record = dict(title="Fictional trial", collections=[], date="2017", files=[file])
    if cohort:
        record["cohort"] = cohort
    save_json(path, record)
    return path


def tick(h):
    with patch.object(h.stop, "wait", side_effect=[False, True]):
        h.work()


def test_reclassified_paper_cannot_use_queued_incoming_consent(home, calls):
    main = article(home.root)
    publish(home.root, main)
    home.sync_catalog()
    assert home.shelf.next("") == PARENT
    # An old attachment has been reparented. Zotero has published its new cohort,
    # but the background catalog loop has not yet updated the queued job.
    publish(home.root, main, "existing")
    tick(home)
    home.sync_catalog()
    tick(home)
    assert not calls


@pytest.mark.parametrize("paused", [False, True])
def test_foreground_indexing_does_not_consume_future_card(home, calls, paused):
    publish(home.root, article(home.root))
    if paused:
        home.sync_catalog()
        home.command(dict(action="pause", paused=True))

    async def ask():
        reading = asyncio.create_task(home.prepare_text(PARENT, None))
        await asyncio.sleep(0)  # Queue the foreground request before the next scanner tick.
        if not paused:
            home.sync_catalog()
        await asyncio.to_thread(tick, home)
        assert await asyncio.wait_for(reading, 3) is None

    asyncio.run(ask())
    assert recall(home.nest, "torque")["items"][0]["readable"]
    if paused:
        assert not calls
        home.command(dict(action="pause", paused=False))
    for _ in range(2):
        home.sync_catalog()
        tick(home)
    assert len(calls) == 1
    assert recall(home.nest, "torque")["items"][0]["card_kind"] == "ai"


@pytest.mark.parametrize("state", ["pending", "running", "retry"])
def test_upgrade_does_not_start_implicit_legacy_work(tmp_path, calls, monkeypatch, state):
    save_json(tmp_path / "settings.json", dict(parser="embedded", reader=True, auto=True))
    path = publish(tmp_path, article(tmp_path), cohort=None)
    shelf = tmp_path / "shelf"
    shelf.mkdir()
    details = compact(dict(errors=dict(main="choose_attachments"))) if state == "retry" else "{}"
    with closing(sqlite3.connect(shelf / "nest.sqlite")) as db, db:
        db.execute("CREATE TABLE jobs(parent PRIMARY KEY,revision,state,details)")
        db.execute(
            "INSERT INTO jobs VALUES(?,?,?,?)",
            (PARENT, str(path.stat().st_mtime_ns), state, details),
        )

    def forbidden(*args, **kwargs):
        pytest.fail("upgrade opened a legacy PDF without an on-demand request")

    monkeypatch.setattr(attachment_roles, "local", forbidden)
    monkeypatch.setattr(parsers, "parse", forbidden)
    h = Home(tmp_path)
    tick(h)  # The worker can wake before the supervisor's first catalog scan.
    h.sync_catalog()
    tick(h)
    assert not calls
    assert h.settings["incoming"] == "cards" and h.settings["existing"] == "demand"
    assert recall(h.nest, "Fictional trial")["items"][0]["readable"] is False


def test_estimate_skips_only_the_version_that_was_read(home, calls):
    def approve(file):
        home.command(
            dict(
                action="settings",
                options=dict(OPTIONS, existing="cards"),
                confirm_existing=True,
                files={PARENT: {MAIN: file["stamp"]}},
            )
        )
        home.sync_catalog()
        tick(home)

    main = article(home.root)
    publish(home.root, main, "existing")
    home.sync_catalog()
    approve(main)
    assert len(calls) == 1
    assert home.card_estimate({PARENT: {MAIN: main["stamp"]}}) == dict(skip=1, calls=0)
    home.command(dict(action="settings", options=OPTIONS.copy()))
    replacement = article(home.root, "A replacement manuscript describes the wet controls at 240 rpm.")
    assert replacement["stamp"] != main["stamp"]
    publish(home.root, replacement, "existing")
    home.sync_catalog()
    estimate = home.card_estimate({PARENT: {MAIN: replacement["stamp"]}})
    assert estimate == dict(skip=0, calls=1)
    approve(replacement)
    assert len(calls) == 1 + estimate["calls"]


def test_old_and_incoming_require_distinct_consent(tmp_path, calls):
    from papercrow.source import Problem

    h = Home(tmp_path)
    main = article(tmp_path)
    publish(tmp_path, main, "existing")
    h.sync_catalog()
    both = dict(OPTIONS, existing="cards")
    with pytest.raises(Problem, match="confirm_auto"):
        h.command(dict(action="settings", options=both, confirm_auto=True))
    with pytest.raises(Problem, match="confirm_auto"):
        h.command(dict(action="settings", options=both, confirm_existing=True, files={}))
    with pytest.raises(Problem, match="confirm_auto"):
        h.command(dict(action="settings", options=dict(parser="embedded", reader=True, auto=True)))
    assert h.settings["incoming"] == h.settings["existing"] == "demand"
    assert h.shelf.next("") is None and not calls


def test_choosing_future_cards_later_never_bills_an_earlier_addition(tmp_path, calls):
    h = Home(tmp_path)
    publish(tmp_path, article(tmp_path))
    h.sync_catalog()
    h.command(dict(action="settings", options=OPTIONS, confirm_auto=True, baseline=[PARENT, MAIN]))
    h = Home(tmp_path)
    h.sync_catalog()
    tick(h)
    assert h.shelf.next("") is None and not calls
    assert h.nest.one("SELECT cohort FROM catalog_state WHERE parent=?", (PARENT,))[0] == "existing"


def test_manual_index_policy_survives_restart_and_adds_only_si(home, calls):
    home.command(dict(action="settings", options=dict(OPTIONS, existing="index", incoming="demand")))
    main = article(home.root)
    path = publish(home.root, main, "existing")
    home.sync_catalog()
    home = Home(home.root)
    tick(home)
    assert not calls and recall(home.nest, "torque")["items"][0]["card_kind"] == "excerpt"
    source = home.root / "si.pdf"
    c = Canvas(str(source))
    c.drawString(40, 680, "Supplementary information")
    c.drawString(40, 650, "Controls at a torque of 65 millinewtons.")
    c.save()
    data = home.catalog.record(PARENT)
    data["files"].append(
        dict(
            key="SUPP0001",
            title="Supporting information",
            filename="si.pdf",
            path=str(source),
            stamp=[source.stat().st_size, source.stat().st_mtime_ns // 1000000],
        )
    )
    save_json(path, data)
    home.sync_catalog()
    with patch.object(parsers, "parse", wraps=parsers.parse) as parse:
        tick(home)
    assert parse.call_count == 1 and parse.call_args.args[0] == source and not calls
    assert recall(home.nest, "millinewtons", role="supplement")["items"][0]["parent"] == PARENT
    assert home.nest.one("SELECT count(*) FROM leaves WHERE parent=?", (PARENT,))[0] == 2


def test_cancelled_automatic_policy_cannot_start_next_queued_pdf(home, calls, monkeypatch):
    publish(home.root, article(home.root))
    home.sync_catalog()
    home.command(dict(action="settings", options=dict(OPTIONS, incoming="demand")))

    def fail(*args, **kwargs):
        pytest.fail("policy turned off before the worker started")

    monkeypatch.setattr(parsers, "parse", fail)
    tick(home)
    home.sync_catalog()
    tick(home)
    assert not calls and home.shelf.next("") is None


def bulk(files, **options):
    return (
        dict(
            action="settings",
            options=dict(OPTIONS, existing="cards"),
            confirm_existing=True,
            confirm_inferred=True,
            files={PARENT: {f["key"]: f["stamp"] for f in files}},
        )
        | options
    )


def test_upgrade_refill_requires_consent_and_keeps_future_scope_separate(home, calls):
    pdf = dict(article(home.root), title="PDF")
    publish(home.root, pdf, "existing")
    home.command(bulk([pdf], confirm_inferred=False))
    home.sync_catalog()
    tick(home)
    assert not calls
    # 0.7.0 recorded neither a skip reason nor a grant for inferred roles.
    with closing(home.nest.connect()) as db, db:
        db.execute("UPDATE jobs SET details=json_remove(details,'$.skipped')")
    save_json(
        home.root / "settings.json",
        {k: v for k, v in home.settings.items() if not k.startswith("inferred_")},
    )
    h = Home(home.root)
    h.command(dict(action="settings", options=dict(OPTIONS, existing="cards")))
    h.sync_catalog()
    tick(h)
    assert not calls
    assert inventory(h.nest, [])["papers"][PARENT]["issue"] == "candidate"
    q = h.queue_status()
    assert (q["fulltext"], q["ai"], q["excerpt"], q["failed"], q["review"]) == (1, 0, 1, 0, 1)
    h.command(bulk([pdf]))
    assert h.settings["inferred_existing"] and not h.settings["inferred_incoming"]
    h = Home(home.root)  # Restart between approval and the first sync.
    h.sync_catalog()
    with patch.object(parsers, "parse", side_effect=AssertionError("already indexed")):
        tick(h)
    assert len(calls) == 1
    q = h.queue_status()
    assert (q["ai"], q["excerpt"], q["failed"], q["review"]) == (1, 0, 0, 0)
    h.command(bulk([pdf]))
    h.sync_catalog()
    assert h.shelf.next("") is None
    assert len(calls) == 1


def test_failed_response_requires_explicit_retry_even_with_the_same_scope(home, calls):
    pdf = article(home.root)
    publish(home.root, pdf, "existing")
    home.command(bulk([pdf]))
    home.sync_catalog()
    with patch("papercrow.home.ChatReader.complete", return_value=("{}", {})) as invalid:
        tick(home)
        invalid.assert_awaited_once()
    assert home.queue_status()["failed"] == 1
    assert inventory(home.nest, [])["papers"][PARENT]["issue"] == "invalid_card"
    home.command(dict(action="settings", options=dict(OPTIONS, existing="cards")))
    home.sync_catalog()
    tick(home)
    assert not calls
    home.command(bulk([pdf]))
    home.sync_catalog()
    tick(home)
    assert len(calls) == 1 and home.queue_status()["ai"] == 1


@pytest.mark.parametrize("fresh", [False, True])
def test_incoming_only_allows_unmarked_files_after_its_own_confirmation(tmp_path, calls, fresh):
    h = Home(tmp_path)
    h.command(dict(action="settings", options=OPTIONS, confirm_auto=True, confirm_inferred=fresh))
    h = Home(tmp_path)
    publish(tmp_path, dict(article(tmp_path), title="PDF"), "incoming")
    h.sync_catalog()
    tick(h)
    assert len(calls) == int(fresh)
    assert h.queue_status()["review"] == int(not fresh)


def test_refill_unlabelled_si_only_and_skip_changed_bytes(home, calls):
    pdf = article(home.root)
    publish(home.root, pdf, "existing")
    home.command(bulk([pdf]))
    home.sync_catalog()
    tick(home)
    assert len(calls) == 1
    source = home.root / "second.pdf"
    c = Canvas(str(source))
    c.drawString(40, 680, "Supporting Information")
    c.drawString(40, 620, "An additional control at a fixed speed of 170 rpm.")
    c.save()
    other = dict(
        key="OTHER001",
        filename="second.pdf",
        title="PDF",
        path=str(source),
        stamp=[source.stat().st_size, source.stat().st_mtime_ns // 1_000_000],
    )
    record = home.catalog.record(PARENT)
    record["files"].append(other)
    save_json(home.catalog.folder / (PARENT + ".json"), record)
    home.sync_catalog()
    tick(home)
    assert len(calls) == 1 and home.queue_status()["review"] == 1
    assert inventory(home.nest, [])["papers"][PARENT]["issue"] == "changed"
    confirm = bulk([pdf, other])
    assert home.card_estimate(confirm["files"]) == dict(skip=0, calls=1)
    home.command(confirm)
    home.sync_catalog()
    tick(home)
    assert [json.loads(body)[0]["role"] for body in calls] == ["main", "supplement"]
    assert home.card_estimate(confirm["files"]) == dict(skip=1, calls=0)
    assert home.queue_status()["review"] == 0


@pytest.mark.parametrize("case", ["unmarked", "ambiguous", "changed", "conflict", "translation"])
def test_new_card_scope_remains_bounded(case, home, calls):
    pdf = dict(article(home.root), title="PDF")
    files = [pdf]
    if case == "changed":
        pdf["stamp"][1] -= 1
    if case == "translation":
        pdf["title"] = "Translation"
    if case == "ambiguous":
        files.append(dict(pdf, key="OTHER002"))
    if case == "conflict":
        source = Path(pdf["path"])
        c = Canvas(str(source))
        c.drawString(40, 680, "DOI: 10.9999/not-this-article")
        c.drawString(40, 620, "A misplaced full text about winter birds.")
        c.save()
        pdf["stamp"] = [source.stat().st_size, source.stat().st_mtime_ns // 1_000_000]
    publish(home.root, pdf, "existing")
    record = home.catalog.record(PARENT)
    save_json(home.catalog.folder / (PARENT + ".json"), dict(record, files=files, doi="10.9999/other"))
    home.command(bulk(files))
    home.sync_catalog()
    tick(home)
    assert len(calls) == (1 if case == "unmarked" else 0)
