import asyncio
import json

import pytest
from reportlab.pdfgen.canvas import Canvas

from papercrow.attachment_roles import identify, validate
from papercrow.home import Home
from papercrow.pairing import save_json
from papercrow.reader import MockReader, Reading, anonymous
from papercrow.shelf import LIB
from papercrow.source import Problem, classify

P = "ARTICLE1"


def test_anonymous_material_distinguishes_email_and_coating_notation():
    material = dict(text="LPSC@Ni83 and test+contact@example.edu.cn (ARTICLE1)", id="local")
    assert anonymous(material, [P]) == {"text": "LPSC@Ni83 and [redacted] ([redacted])"}


def pdf(root, key, text):
    file = root / (key + ".pdf")
    c = Canvas(str(file))
    for n, line in enumerate(text.splitlines()):
        c.drawString(36, 750 - 18 * n, line)
    c.save()
    return dict(key=key, title="PDF", filename="paper.pdf", path=str(file))


def rig(tmp_path, texts):
    save_json(tmp_path / "context.json", dict(data=str(tmp_path), library=1, parent=P))
    home = Home(tmp_path)
    files = [pdf(tmp_path, "PAPER00" + str(n), txt) for n, txt in enumerate(texts, 1)]
    save_json(
        home.catalog.folder / (P + ".json"), dict(title="Demo", files=files, collections=[], date="")
    )
    home.shelf.enqueue(P, "1")
    return home


def test_pdf_text_duplicates_preserve_originals(tmp_path):
    text = "\n".join(f"Page header identical. This is the original text on line {i}." for i in range(9))
    home = rig(tmp_path, [text, text])
    assert home.shelf.run(P)["state"] == "ready"
    assert [f["role"] for f in home.selected()["files"]] == ["main", "duplicate"]
    assert len(home.nest.card(LIB, P)["versions"]) == 1
    assert (tmp_path / "PAPER002.pdf").is_file()
    pdf(tmp_path, "PAPER002", text + "\nThe result differs here.")
    assert [f["role"] for f in home.selected()["files"]] == ["candidate", "candidate"]


def test_local_si_without_filenames_never_authorizes_a_call(tmp_path):
    home = rig(
        tmp_path,
        [
            "Supporting Information\nMaterial characterization and reference samples.",
            "A study of crystal structure and the comparison of two samples.",
        ],
    )

    class NeverSend:
        async def complete(self, *args):
            pytest.fail("Inferred role should not give authorization")

    assert home.shelf.run(P, Reading(home.nest, NeverSend()))["state"] == "ready"
    assert [f["role"] for f in home.selected()["files"]] == ["supplement", "main"]
    assert len(home.nest.card(LIB, P)["supplements"]) == 1


@pytest.mark.parametrize(
    "name,role",
    [
        ("Dual‐Binder and Si-based anodes.pdf", "candidate"),
        ("Dual Electrolyte and Si anodes.pdf", "candidate"),
        ("All solid state dual-phase cathode.pdf", "candidate"),
        ("electrode_SI.pdf", "supplement"),
        ("electrode_dual.pdf", "translation"),
        ("deepseek-crop-compare", "translation"),
    ],
)
def test_scientific_terms_are_not_attachment_labels(name, role):
    assert classify(dict(key="TEST0001", filename=name)).role == role


def test_cover_heading_vs_body_reference(tmp_path):
    home = rig(
        tmp_path,
        [
            "Article\nAn experimental study\nSupporting information is available online.",
            "Journal of materials\nArticle\nAn experimental study\nBy the authors\n[Supplementary information]",
        ],
    )
    assert [f["role"] for f in home.selected()["files"]] == ["main", "supplement"]


def ambiguous_request(tmp_path, monkeypatch):
    home = rig(
        tmp_path,
        [
            "A study on the behavior of ceramic powder during mixing.",
            "Table S1. Additional measurements for the powder during mixing.",
            "Accepted version. A study on the behavior of ceramic powder.",
            "Supporting Information\nExtra measurements on the speed of mixing.",
        ],
    )
    assert home.shelf.run(P)["state"] == "retry"
    home.settings["reader"] = True
    monkeypatch.setattr("papercrow.home.stored", lambda k: "dummy")
    scope = {f["key"]: [f["role"], f["stamp"]] for f in home.selected()["files"]}
    return home, dict(action="make_card", parent=P, resolve=True, confirm=True, scope=scope)


def test_one_click_resolves_and_reads_only_the_confirmed_versions(tmp_path, monkeypatch):
    h, request = ambiguous_request(tmp_path, monkeypatch)
    for wrong in [dict(scope={}), dict(confirm=False), dict(resolve=False)]:
        with pytest.raises(Problem, match="select_again"):
            h.command(dict(request, **wrong))
    h.command(request)
    seen = []

    class Model(MockReader):
        async def complete(self, messages):
            data = json.loads(messages[1]["content"])
            if isinstance(data, dict):
                assert set(data) == {"f1", "f2", "f3"}
                seen.append("resolve")
                return '{"f1":"main","f2":"supplement","f3":"alternate"}', {}
            seen.append(data[0]["role"])
            return await super().complete(messages)

    reader = Reading(h.nest, Model())
    result = h.shelf.run(P, reader, confirmed=h.manual.pop(P), identify=h.identifications.pop(P))
    assert result["state"] == "ready"
    assert seen == ["resolve", "main", "supplement", "supplement"]
    assert reader.max_chars == 12000
    assert set(h.nest.card(LIB, P)["versions"]) == {"PAPER001", "PAPER002", "PAPER004"}
    assert [i["role"] for i in h.panel()["files"]] == ["main", "supplement", "alternate", "supplement"]
    assert h.panel()["model"] == "mock"


@pytest.mark.parametrize("mode", ["unclear", "changed", "restart"])
def test_no_followup_charge_without_valid_resolution(tmp_path, monkeypatch, mode):
    h, request = ambiguous_request(tmp_path, monkeypatch)
    h.command(request)
    calls = []

    class Model:
        async def complete(self, messages):
            calls.append(1)
            assert isinstance(json.loads(messages[1]["content"]), dict)
            if mode == "changed":
                pdf(tmp_path, "PAPER004", "Supporting Information\nAn entirely new set of results.")
            return '{"f1":"main","f2":"supplement","f3":"%s"}' % (
                "unknown" if mode == "unclear" else "alternate"
            ), {}

    if mode == "restart":
        h = Home(tmp_path)
    result = h.shelf.run(
        P,
        Reading(h.nest, Model()),
        confirmed=h.manual.pop(P, None),
        identify=h.identifications.pop(P, None),
    )
    assert result["state"] == "retry"
    assert len(calls) == (0 if mode == "restart" else 1)
    assert not h.catalog.role_path(P).exists()
    assert not h.panel().get("model")


def test_failed_supplement_keeps_successful_main_and_local_evidence(tmp_path, monkeypatch):
    h = rig(
        tmp_path,
        [
            "Supplementary Information\nSome further details about control samples.",
            "Abstract. We measured the speed of the mixing blade at 40 C.",
        ],
    )
    assert h.shelf.run(P)["state"] == "ready"
    h.settings["reader"] = True
    monkeypatch.setattr("papercrow.home.stored", lambda k: "dummy")
    scope = {f["key"]: [f["role"], f["stamp"]] for f in h.selected()["files"]}
    h.command(dict(action="make_card", parent=P, confirm=True, scope=scope))

    class Model(MockReader):
        async def complete(self, messages):
            if json.loads(messages[1]["content"])[0]["role"] == "supplement":
                raise Problem("invalid_card")
            return await super().complete(messages)

    result = h.shelf.run(P, Reading(h.nest, Model()), confirmed=h.manual.pop(P))
    assert result["failures"] == {"PAPER001": "invalid_card"}
    assert h.panel()["trouble"] == {"PAPER001": "reader_failed"}
    card = h.nest.card(LIB, P)
    assert card["model"] == "mock"
    assert card["supplements"][0]["model"] == "local_excerpt"
    assert "PAPER001/reader_failed" in card["coverage"]["missing"]
    assert h.panel()["reader_errors"] == {"PAPER001": "invalid_card"}

    retry = dict(action="make_card", parent=P, confirm=True, scope=scope, retry_si=["PAPER001"])
    with pytest.raises(Problem, match="select_again"):
        h.command(dict(retry, retry_si=["PAPER002"]))

    calls = []

    class SupplementOnly(MockReader):
        async def complete(self, messages):
            calls.append(json.loads(messages[1]["content"])[0]["role"])
            return json.dumps({"summary": {"text": "补充对照", "refs": ["e1"]}}), {}

    h.command(retry)
    result = h.shelf.run(
        P, Reading(h.nest, SupplementOnly()), confirmed=h.manual.pop(P), retry_si=h.retry_si.pop(P)
    )
    assert result["state"] == "ready" and calls == ["supplement"]
    updated = h.nest.card(LIB, P)
    assert updated["summary"] == card["summary"]
    assert updated["supplements"][0]["summary"]["text"] == "补充对照"
    assert not h.panel()["trouble"]
    with pytest.raises(Problem, match="select_again"):
        h.command(retry)


def test_mixed_articles_are_not_si_candidates(tmp_path, monkeypatch):
    h = rig(tmp_path, ["DOI: 10.1234/example\nOur article", "DOI: 10.5678/other\nUnrelated article"])
    save_json(h.catalog.folder / (P + ".json"), dict(h.catalog.record(P), doi="10.1234/example"))
    p = h.selected()
    assert p["role_conflict"]
    h.settings["reader"] = True
    monkeypatch.setattr("papercrow.home.stored", lambda k: "dummy")
    scope = {f["key"]: [f["role"], f["stamp"]] for f in p["files"]}
    with pytest.raises(Problem, match="select_again"):
        h.command(dict(action="make_card", parent=P, confirm=True, resolve=True, scope=scope))


def test_model_selection_only_after_consent_persists_and_invalidates(tmp_path, monkeypatch):
    home = rig(
        tmp_path,
        [
            "This PDF has more experimental control data. test@example.org",
            "The main text about the synthesis of a ceramic. ARTICLE1 PAPER002",
        ],
    )
    assert home.shelf.run(P)["state"] == "retry"
    scope = {f["key"]: f["stamp"] for f in home.selected()["files"]}
    request = dict(action="identify", parent=P, scope=scope, confirm=True)
    with pytest.raises(Problem, match="key_required"):
        home.command(request)
    home.settings["reader"] = True
    monkeypatch.setattr("papercrow.home.stored", lambda k: "dummy")
    for changed in [dict(confirm=False), dict(scope={})]:
        with pytest.raises(Problem, match="select_again"):
            home.command(dict(request, **changed))
    home.command(request)

    class Classifier:
        calls = 0

        async def complete(self, messages):
            self.calls += 1
            body = messages[1]["content"]
            assert not any(s in body for s in ["ARTICLE1", "PAPER00", "@", "paper.pdf", str(tmp_path)])
            assert set(json.loads(body)) == {"f1", "f2"}
            return '{"f1":"supplement","f2":"main"}', {}

    reader = Classifier()
    assert (
        home.shelf.run(P, Reading(home.nest, reader), identify=home.identifications.pop(P))["state"]
        == "ready"
    )
    assert reader.calls == 1
    reopened = Home(tmp_path)
    assert [f["role"] for f in reopened.selected()["files"]] == ["supplement", "main"]
    assert reopened.nest.card(LIB, P)["model"] == "local_excerpt"
    pdf(tmp_path, "PAPER001", "A new version with entirely different experiments.")
    assert [f["role"] for f in home.selected()["files"]] == ["candidate", "candidate"]
    with pytest.raises(Problem, match="select_again"):
        asyncio.run(identify(home.catalog, P, scope, Reading(home.nest, reader)))
    assert reader.calls == 1


@pytest.mark.parametrize(
    "reply",
    [
        None,
        {},
        {"f1": "main", "f2": "main"},
        {"f1": "unknown", "f2": "main"},
        {"f1": "main", "f2": "supplement", "extra": "main"},
    ],
)
def test_incomplete_or_conflicting_roles_do_not_apply(reply):
    with pytest.raises(Problem, match="roles_uncertain"):
        validate(reply, ["f1", "f2"])


def test_old_ambiguous_cards_rechecked_once_without_external_calls(tmp_path):
    from contextlib import closing

    text = "\n".join(f"Page header. This is the original text on line {i}." for i in range(10))
    h = rig(tmp_path, [text, text])
    with closing(h.nest.connect()) as db, db:
        db.execute(
            "UPDATE jobs SET state='retry',details=? WHERE parent=?",
            (json.dumps({"errors": {"main": "choose_attachments"}}), P),
        )
        db.execute("INSERT INTO jobs VALUES(?,?,?,?)", ("ARTICLE2", "2", "ready", "{}"))
    upgraded = Home(tmp_path)
    assert upgraded.shelf.next(P) == P

    class NoCall:
        async def complete(self, *args):
            pytest.fail("rechecking a role should not bill a reader")

    assert upgraded.shelf.run(P, Reading(upgraded.nest, NoCall()))["state"] == "ready"
    assert Home(tmp_path).shelf.next(P) is None


def test_open_previously_ready_card_repairs_missing_si_locally(tmp_path):
    from contextlib import closing

    h = rig(tmp_path, ["Abstract. We measured the cycle life of the sample at 40 C."])
    assert h.shelf.run(P)["state"] == "ready"
    record = h.catalog.record(P)
    record["files"].append(pdf(tmp_path, "PAPER002", "Supplemental Information\nExtra control data."))
    save_json(h.catalog.folder / (P + ".json"), record)
    with closing(h.nest.connect()) as db, db:
        db.execute("UPDATE jobs SET details=? WHERE parent=?", (json.dumps(dict(roles_checked=True)), P))
    assert h.panel()["job"] == "pending"
    assert h.shelf.run(P, Reading(h.nest, MockReader()))["state"] == "ready"
    assert h.panel()["model"] == "local_excerpt"
    assert any(pt["kind"] == "supplement" for pt in h.panel()["points"])
    assert not h.shelf.recheck_old_card(P)
