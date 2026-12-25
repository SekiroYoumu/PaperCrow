import json
import sqlite3
import sys
from contextlib import closing
from pathlib import Path
from subprocess import CompletedProcess
from tempfile import TemporaryDirectory
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from reportlab.pdfgen.canvas import Canvas

from papercrow import acquire, library
from papercrow.desk import Desk
from papercrow.evidence import Document
from papercrow.nest import Nest
from papercrow.recall import recall
from papercrow.scout import crossref, matches, mentioned, references, trace
from papercrow.source import Attachment, Fixtures, Problem, Zotero

DOI = "10.1234/registry.19"
META = dict(
    doi=DOI,
    title="A comparison of observations and simulations",
    year="2019",
    authors=["Li", "Wu"],
    volume="23",
    page="81-91",
)
RAW = "7 J. Li and T. Wu, Journal A, 2019, 23, 81–91."


def test_reference_boundaries_and_multiple_sequences():
    source = Fixtures()
    a = Attachment(
        "MAIN0001",
        "main",
        "",
        text="Claim.7\n\n# References\n" + RAW + " 8 T. Wu, Journal B, 2020, 13, 728.",
    )
    b = Attachment("SUPP0001", "supplement", "", text="# References\n[7] Wu, T., 2018, 30, 756.")
    source.items["NEGATIVE"] = [a, b]
    doc = Document("users/0", "NEGATIVE", a)
    assert list(references(doc, "7"))[0]["reference"] == RAW
    desk = Desk(source)
    assert trace(desk, "7", parent="NEGATIVE")["status"] == "choose_reference"
    assert trace(desk, "8", evidence_id=doc.blocks[0].eid)["status"] == "marker_not_confirmed"
    assert mentioned("report<sup>5–9</sup>", "7") and not mentioned("0.7 V", "7")
    assert matches(RAW, META)
    assert not matches(RAW, META | dict(authors=["Smith"]))
    assert not matches('Li, Wu, "A totally different research title" 2019, 23, 81–91.', META)
    assert not matches(RAW, META | dict(year="2020"))


def test_page_headings_preserve_embedded_bibliography_boundaries():
    item = Attachment(
        "MAIN0001",
        "main",
        "",
        text=(
            "# PDF 2\n\nReferences in the main text.\n\n1. Example of an experiment.\n\n"
            "# PDF 8\n\nReferences\n\n1. J. Lee, Journal 5 (2022).\n\n"
            "# PDF 9\n\n2. Y. Zhang, Journal A,\n\n2024, 8, 10–12.\n\n"
            "3. Q. Zhao, Journal B (2025).\n\nAuthor contributions\n\n4. Not a source."
        ),
    )
    doc = Document("users/0", "NEGATIVE", item)
    assert len(list(references(doc, "1"))) == 1
    (row,) = references(doc, "2")
    assert len(row["ids"]) == 2
    assert row["reference"].endswith("10–12.")
    assert doc.resolve(row["id"]).heading == "PDF 9"
    assert not list(references(doc, "4"))


@pytest.mark.parametrize("heading", ["References\n", "Reference\n\n", ""])
def test_reference_title_may_share_a_block_or_be_missing(heading):
    body = "1. Li, A. (2024) One.\n\n2. Wu, B. (2025) Two.\n\n3. Zhang, R. (2026) Three."
    item = Attachment("MAIN0001", "main", "", text="# PDF 4\n\n" + heading + body)
    doc = Document("users/0", "NEGATIVE", item)
    assert list(references(doc, "2"))[0]["reference"] == "2. Wu, B. (2025) Two."
    steps = "1. Add salt.\n\n2. Mix powder.\n\n3. Wash the sample."
    other = Attachment("MAIN0002", "main", "", text="# PDF 4\n\n" + steps)
    assert not list(references(Document("users/0", "NEGATIVE", other), "1"))


def test_grouped_reference_keeps_all_parts_and_never_picks_the_first_doi(monkeypatch):
    group = "[1] a) J. Li, A 2025, 10.1234/a; b) Q. Zhou, B 2024, 10.1234/b."
    item = Attachment("MAIN0001", "main", "", text="# PDF 7\n\n" + group + "\n[2] a) M. Xu, C 2023, 5.")
    source = Fixtures()
    source.items["NEGATIVE"] = [item]
    monkeypatch.setattr("papercrow.scout.resolve", lambda *a: pytest.fail("ambiguous DOI"))
    row = trace(Desk(source), "1", parent="NEGATIVE", online=True)
    assert row["status"] == "grouped_reference"
    assert row["reference"] == group


def test_external_status():
    with pytest.raises(Problem, match="rate_limited"):
        crossref(DOI, transport=httpx.MockTransport(lambda req: httpx.Response(429)))


def test_choose_reference_uses_current_source(monkeypatch):
    with TemporaryDirectory() as tmp:
        desk = desk_at(tmp)
        main = Attachment("MAIN0001", "main", "", text="# References\n" + RAW)
        si = Attachment("SUPP0001", "supplement", "", text="# References\n[7] Wu, T., 2018, 30, 756.")
        monkeypatch.setattr(desk, "originals", lambda *args: [main, si])
        selected = trace(desk, "7", parent="NEGATIVE")["choices"][1]["id"]
        assert trace(desk, "7", parent="NEGATIVE", reference_id=selected)["attachment"] == si.key
        with pytest.raises(Problem, match="conflicting_location"):
            trace(desk, "7", attachment=main.key, reference_id=selected)
        monkeypatch.setattr(
            desk,
            "originals",
            lambda *args: [Attachment(si.key, "supplement", "", text="# References\n" + RAW)],
        )
        with pytest.raises(Problem, match="evidence_changed"):
            trace(desk, "7", reference_id=selected)


def fake_pdf(work, part="main", record=META):
    path = work / "paper.pdf"
    c = Canvas(str(path))
    if part == "supplement":
        c.drawString(40, 800, "Supplementary Material")
    if part == "preprint":
        c.drawString(40, 800, "Preprint")
    c.drawString(40, 750, record["title"])
    c.drawString(40, 680, "J. Li and T. Wu")
    c.drawString(40, 640, record["doi"])
    c.save()
    return path


def desk_at(folder):
    src = Zotero(None, transport=httpx.MockTransport(lambda req: httpx.Response(200, json=[])))
    nest = Nest(src, dict(root=folder, parser="local"))
    desk = Desk(nest)
    desk.scout = dict(enabled=True)
    return desk


def test_preprint_is_never_returned_as_journal(monkeypatch):
    monkeypatch.setattr(acquire, "crossref", lambda doi: [META])
    monkeypatch.setattr("papercrow.parsers.parse", lambda *args: ("Reported experiment.", {}))
    with TemporaryDirectory() as tmp:
        desk = desk_at(tmp)
        saved = acquire.fetch(
            desk,
            DOI,
            "preprint",
            arxiv="1234.56789",
            provider=lambda s, i, path: fake_pdf(path, "preprint"),
        )
        assert desk.inspect("local/0", saved["parent"])["attachments"][0]["role"] == "preprint"
        assert not recall(desk.source, "experiment", library="local/0", role="main")["items"]
        assert recall(desk.source, "experiment", library="local/0", role="preprint")["items"]


def test_stage_and_retry(monkeypatch):
    calls = []

    def provider(settings, identifier, work):
        calls.append(identifier)
        return fake_pdf(work, "supplement" if identifier.endswith("s001") else "main")

    def parse(*args):
        calls.append("parse")
        return "Figure 1. A complete experiment at 1 MPa.", {}

    monkeypatch.setattr(acquire, "crossref", lambda doi: [META])
    monkeypatch.setattr("papercrow.parsers.parse", parse)
    with TemporaryDirectory() as tmp:
        desk = desk_at(tmp)

        def offer(**kw):
            return acquire.fetch(desk, DOI, provider=provider, **kw)

        main = offer()
        assert main["status"] == "ready" and offer()["parse"] == "reused"
        assert offer(part="supplement")["status"] == "si_identifier_required"
        si = offer(part="supplement", si_doi=DOI + ".s001")
        assert si["parent"] == main["parent"] and si["attachment"] != main["attachment"]
        assert calls == [DOI, "parse", DOI + ".s001", "parse"]
        r = recall(desk.source, library="local/0", query="experiment", role="supplement")
        assert "complete" in desk.read(evidence_id=r["items"][0]["id"])["text"]
        pdf = next((Path(tmp) / "staged").rglob("*-main.pdf"))
        pdf.write_bytes(b"changed")
        assert offer()["status"] == "staged_file_changed"
        assert len(calls) == 4


@pytest.mark.parametrize("code", ["login_required", "rate_limited", "access_denied"])
def test_retry_gate(monkeypatch, code):
    calls = []

    def blocked(*args):
        calls.append(1)
        raise Problem(code)

    monkeypatch.setattr(acquire, "crossref", lambda doi: [META])
    with TemporaryDirectory() as tmp:
        desk = desk_at(tmp)
        for retry in (False, False, True):
            assert acquire.fetch(desk, DOI, provider=blocked, retry=retry)["status"] == code
        assert len(calls) == 2


def test_wrong_attachment():
    with TemporaryDirectory() as tmp:
        path = fake_pdf(Path(tmp))
        for other, part in [
            (META | dict(doi=DOI + "1"), "main"),
            (META, "supplement"),
            (META, "preprint"),
        ]:
            with pytest.raises(Problem):
                acquire.inspect_pdf(path, other, part)


def test_scansci_merges_only_identical_copies(monkeypatch):
    def received(*args, **kwargs):
        return CompletedProcess(args, 0, stdout=b'{"state":"received"}')

    monkeypatch.setattr(acquire.subprocess, "run", received)
    with TemporaryDirectory() as tmp:
        work = Path(tmp)
        settings = dict(python=sys.executable, profile=work / "profile")
        pdf = fake_pdf(work)
        data = pdf.read_bytes()
        (work / "source2.pdf").write_bytes(data)
        other = work / "source3.pdf"
        other.write_bytes(data)
        chosen = acquire.scan(settings, DOI, work)
        assert chosen.read_bytes() == data
        assert acquire.inspect_pdf(chosen, META, "main")
        with pytest.raises(Problem, match="si_unconfirmed"):
            acquire.inspect_pdf(chosen, META, "supplement")
        # Same length and same identifying metadata, different bytes.
        other.write_bytes(data[:-1] + b" ")
        with pytest.raises(Problem, match="ambiguous_download"):
            acquire.scan(settings, DOI, work)


def test_only_main_present(monkeypatch):
    with TemporaryDirectory() as tmp:
        desk = desk_at(tmp)
        source = desk.source.source
        record = dict(key="PARENT01", DOI=DOI, title=META["title"])
        source.transport = httpx.MockTransport(lambda req: httpx.Response(200, json=[{"data": record}]))
        monkeypatch.setattr(desk, "originals", lambda *_: [Attachment("MAIN0001", "main", "")])
        assert acquire.local(desk, META, "main")["status"] == "in_library"
        assert acquire.local(desk, META, "supplement") is None
        record["DOI"] = "10.1234/different"
        assert acquire.local(desk, META, "main")["status"] == "check_identity"


def test_openurl_tsinghua_and_other_institutions():
    doi = "10.1021/example.000000"
    lookup = library.lookup({"openurl": library.TSINGHUA}, doi)
    old = library.TSINGHUA.replace(".com.cn/", ".com/")
    assert library.lookup({"openurl": old}, doi) == lookup
    u = urlsplit(lookup["openurl"])
    assert u.hostname == "tsinghua-primo.hosted.exlibrisgroup.com.cn"
    query = parse_qs(u.query)
    assert query["institution"] == query["vid"] == ["86THU"]
    assert query["rft_id"] == ["info:doi/" + doi]
    assert (
        lookup["gateway"] == "https://tlink.lib.tsinghua.edu.cn/go?url=https://pubs.acs.org/doi/" + doi
    )
    assert "gateway" not in library.lookup({"openurl": library.TSINGHUA}, DOI)
    other = library.lookup({"openurl": "https://library.example/resolve"}, doi)
    assert "gateway" not in other and "databases" not in other
    assert parse_qs(urlsplit(other["openurl"]).query)["rft_id"] == ["info:doi/" + doi]
    for unsafe in (
        "http://lib.example/",
        "https://user@lib.example/",
        "https://lib.example/?session=abc",
        "https://lib.example/#cookie",
        "https://lib.example/resolve;jsessionid=abc",
    ):
        with pytest.raises(Problem, match="invalid_resolver"):
            library.lookup({"openurl": unsafe}, doi)


def test_library_lookup_keeps_local_priority_and_resumes_saved_failure(monkeypatch):
    calls = []

    def miss(*args):
        calls.append(1)
        raise Problem("no_authorized_copy")

    monkeypatch.setattr(acquire, "crossref", lambda doi: [META])
    with TemporaryDirectory() as tmp:
        desk = desk_at(tmp)
        with pytest.raises(Problem, match="library_not_configured"):
            acquire.fetch(desk, DOI, via_library=True)
        assert acquire.fetch(desk, DOI, provider=miss)["status"] == "no_authorized_copy"
        desk.scout["openurl"] = library.TSINGHUA
        result = acquire.fetch(desk, DOI, provider=miss)
        assert (
            result["status"] == "library_worker_not_configured"
            and result["previous"] == "no_authorized_copy"
        )
        assert "openurl" not in result and "download_id" not in str(result)
        assert len(calls) == 1

        def limited(*args):
            raise Problem("rate_limited")

        assert acquire.fetch(desk, DOI, provider=limited, retry=True)["status"] == "rate_limited"
        monkeypatch.setattr(acquire, "local", lambda *_: dict(status="in_library"))
        assert acquire.fetch(desk, DOI, via_library=True)["status"] == "in_library"


def test_library_worker_login_rejoin_and_read(monkeypatch):
    from papercrow.paper import deliver

    launches = []
    monkeypatch.setattr(acquire, "crossref", lambda doi: [META])
    monkeypatch.setattr(
        "papercrow.parsers.parse", lambda *args: ("Diffusion measurements at room temperature.", {})
    )

    def run(settings, doi, folder):
        launches.append(doi)
        (folder / "state").write_text("login_required")

    monkeypatch.setattr(library, "run_browser", run)
    with TemporaryDirectory() as tmp:
        desk = desk_at(tmp)
        desk.scout.update(openurl=library.TSINGHUA, browser_worker="test")
        result = deliver(desk, DOI, via_library=True)
        assert result["status"] == "login_required" and "openurl" not in result
        assert deliver(desk, DOI)["status"] == "login_required"
        folder = library.spool(Path(tmp), DOI)
        fake_pdf(folder).rename(folder / "article.pdf")
        (folder / "state").write_text("received")
        done = deliver(desk, DOI, question="Diffusion measurements", at="b1")
        assert done["channel"] == "openurl" and done["status"] == "ready"
        assert "temperature" in done["reading"]["hits"][0]["text"]
        assert "Diffusion" in done["location"]["text"]
        assert "filing" not in done and not (folder / "article.pdf").exists()
        assert deliver(desk, DOI)["parse"] == "reused"
        assert launches == [DOI]
        with pytest.raises(Problem, match="filing_requires_confirmation"):
            deliver(desk, DOI, file_to="users/0")
        with pytest.raises(Problem, match="invalid_collection"):
            deliver(desk, DOI, file_to="../invalid", confirm_file=True)


def test_library_launch_after_scansci_miss(monkeypatch):
    monkeypatch.setattr(acquire, "crossref", lambda doi: [META])
    monkeypatch.setattr("papercrow.parsers.parse", lambda *args: ("New article.", {}))
    with TemporaryDirectory() as tmp:
        desk = desk_at(tmp)
        desk.scout.update(openurl=library.TSINGHUA, browser_worker="test")

        def miss(*args):
            raise Problem("no_authorized_copy")

        def run(settings, doi, folder):
            fake_pdf(folder).rename(folder / "article.pdf")
            (folder / "state").write_text("received")

        monkeypatch.setattr(library, "run_browser", run)
        r = acquire.fetch(desk, DOI, provider=miss)
        assert r["previous"] == "no_authorized_copy" and r["channel"] == "openurl"
        assert r["status"] == "ready" and "next" not in r


def test_library_pdf_handoff(monkeypatch):
    monkeypatch.setattr(acquire, "crossref", lambda doi: [META])
    monkeypatch.setattr(
        "papercrow.parsers.parse", lambda *args: ("An isolated subscription experiment.", {})
    )
    with TemporaryDirectory() as tmp:
        root = Path(tmp)
        settings = dict(openurl=library.TSINGHUA, t3_downloads=str(root / "downloads"))
        desk = desk_at(tmp)
        desk.scout.update(settings)
        did = "a" * 64 + "/12345678-1234-1234-1234-123456789abc"
        file = root / "downloads" / did
        file.parent.mkdir(parents=True)

        def attach(**kwargs):
            return acquire.fetch(
                desk,
                DOI,
                via_library=True,
                download_id=did,
                provider=lambda *_: pytest.fail("browser import must never ask another provider"),
                **kwargs,
            )

        with pytest.raises(Problem, match="invalid_download_id"):
            acquire.fetch(desk, DOI, via_library=True, download_id="../file.pdf")
        with pytest.raises(Problem, match="invalid_identifier"):
            attach(publisher_url="https://example.org/?session=private")
        with pytest.raises(Problem, match="invalid_identifier"):
            attach(part="supplement")
        assert attach()["status"] == "browser_download_missing"
        file.write_bytes(b"<html>Sign in</html>")
        assert attach()["status"] == "not_pdf"
        fake_pdf(root, record=META | dict(doi=DOI + "0")).replace(file)
        assert attach()["status"] == "doi_unconfirmed"
        fake_pdf(root, "supplement").replace(file)
        assert attach()["status"] == "edition_mismatch"
        fake_pdf(root, "preprint").replace(file)
        assert attach()["status"] == "edition_mismatch"
        assert not (root / "staged").exists()
        fake_pdf(root).replace(file)
        result = attach()
        assert result["status"] == "ready" and result["channel"] == "library_browser"
        assert result["library"] == "local/0" and result["part"] == "main"
        file.unlink()
        with closing(sqlite3.connect(root / "acquisition.sqlite")) as db:
            raw = db.execute("SELECT result FROM requests").fetchone()[0]
            assert did not in raw and "downloads" not in raw and json.loads(raw)["source"] == DOI
        desk = desk_at(tmp)
        monkeypatch.setattr(acquire, "crossref", lambda *_: pytest.fail("already cached"))
        assert acquire.fetch(desk, DOI)["parse"] == "reused"
        ref = {k: result[k] for k in ("library", "parent", "attachment")}
        assert "isolated subscription" in desk.read(**ref, at="b1")["text"]


def test_filed_attachment_reuses_local_object(monkeypatch):
    with TemporaryDirectory() as tmp:
        check_filed(Path(tmp), monkeypatch)


def test_filing_requires_consent_and_retries_only_missing_attachment(monkeypatch):
    from papercrow import filing

    with TemporaryDirectory() as tmp:
        desk = desk_at(tmp)
        desk.personal_library = 1
        monkeypatch.setattr(acquire, "crossref", lambda doi: [META])
        monkeypatch.setattr("papercrow.parsers.parse", lambda *args: ("One sentence.", {}))
        stage = acquire.fetch(desk, DOI, provider=lambda s, i, work: fake_pdf(work))
        monkeypatch.setattr(
            filing, "bibliographic", lambda r: dict(id="paper", url="https://doi.org/" + DOI)
        )
        monkeypatch.setattr(filing, "adopt", lambda *a: dict(status="verified"))
        rows, items, posts, sessions = [], [], [], []
        targets = [dict(id="L1", name="Mine"), dict(id="C42", name="Project")]
        selection = dict(libraryID=1, libraryEditable=True, filesEditable=True, targets=targets)

        def connector(req):
            path = req.url.path
            if path == "/api/users/0/items/top":
                return httpx.Response(200, json=rows)
            if path == "/api/users/0/collections/COLLECT1":
                return httpx.Response(200, json={"data": {"name": "Project"}})
            if path == "/connector/getSelectedCollection":
                return httpx.Response(200, json=selection)
            posts.append(path)
            if path == "/connector/saveItems":
                sessions.append(json.loads(req.content)["sessionID"])
                rows.append(
                    dict(
                        data=dict(
                            itemType="journalArticle",
                            title=META["title"],
                            key="PARENT01",
                            DOI=DOI,
                            collections=[],
                        )
                    )
                )
                return httpx.Response(201)
            if path == "/connector/updateSession":
                payload = json.loads(req.content)
                assert payload["target"] == "C42" and payload["sessionID"] == sessions[0]
                rows[0]["data"]["collections"] = ["COLLECT1"]
                return httpx.Response(200)
            assert path == "/connector/saveAttachment"
            meta = json.loads(req.headers["X-Metadata"])
            assert meta["sessionID"] == sessions[0] and meta["parentItemID"] == "paper"
            if posts.count(path) == 1:
                return httpx.Response(503)
            pdf = Path(tmp) / "accepted.pdf"
            pdf.write_bytes(req.content)
            items.append(Attachment("ATTACH01", "main", "", pdf=pdf))
            return httpx.Response(201)

        source = desk.source.source
        monkeypatch.setattr(source, "transport", httpx.MockTransport(connector))
        monkeypatch.setattr(source, "fetch", lambda lib, parent, keys: items)

        def file_it(consent=True):
            return filing.file_once(desk, stage, "COLLECT1", consent)

        with pytest.raises(Problem, match="filing_requires_confirmation"):
            file_it(False)
        selection["libraryID"] = 2
        with pytest.raises(Problem, match="personal_library_not_selected"):
            file_it()
        selection["libraryID"] = 1
        targets.append(dict(id="C43", name="Project"))
        with pytest.raises(Problem, match="ambiguous_collection"):
            file_it()
        targets.pop()
        assert not posts
        with pytest.raises(Problem, match="attachment_not_saved"):
            file_it()
        for _ in range(2):
            assert file_it()["status"] == "verified"
        with pytest.raises(Problem, match="destination_conflict"):
            filing.file_once(desk, stage, "users/0", True)
        assert posts == [
            "/connector/saveItems",
            "/connector/updateSession",
            "/connector/saveAttachment",
            "/connector/saveAttachment",
        ]
        assert len(rows) == len(items) == 1


def check_filed(tmp_path, monkeypatch):
    import shutil

    from papercrow.adopt import adopt
    from papercrow.index import build

    desk = desk_at(tmp_path)
    calls = []

    def parse(*args):
        calls.append(1)
        return "A complete experiment at 1 MPa.", {}

    monkeypatch.setattr(acquire, "crossref", lambda doi: [META])
    monkeypatch.setattr("papercrow.parsers.parse", parse)
    acquire.fetch(desk, DOI, provider=lambda s, i, path: fake_pdf(path))
    nest = desk.source
    source = nest.source
    # A separate, already indexed paper must survive adoption.
    older = Attachment("MAINA001", "main", "", text="Previous record available.")
    papers = {
        "OLDER001": dict(
            doi="10.1234/old",
            title="An older paper",
            date="2001",
            authors=["Another"],
            collections=[],
            files=[older],
        )
    }
    monkeypatch.setattr(source, "inventory", lambda lib: papers)
    monkeypatch.setattr(source, "fetch", lambda lib, parent, keys: papers[parent]["files"])
    nest.ingest("users/0", "OLDER001", older)
    build(nest)
    pdf = tmp_path / "filed-main.pdf"
    shutil.copyfile(next((tmp_path / "staged").rglob("*-main.pdf")), pdf)
    papers["PARENT01"] = dict(
        doi=DOI,
        title=META["title"],
        date="2019",
        authors=["Smith"],
        collections=["SAMPLE01"],
        files=[Attachment("MAIN0001", "main", "", pdf=pdf, state="pending")],
    )

    def verify():
        return adopt(nest, DOI, "main", "PARENT01", "MAIN0001")

    with pytest.raises(Problem, match="parent_mismatch"):
        verify()
    papers["PARENT01"]["authors"] = ["Li", "Wu"]
    for _ in range(2):
        assert verify()["parse"] == "reused"
    for q, expected in [("experiment", "PARENT01"), ("previous", "OLDER001")]:
        hit = recall(nest, query=q)["items"][0]
        assert hit["parent"] == expected and q in desk.read(evidence_id=hit["id"])["text"].lower()
    pdf.write_bytes(b"replaced")
    with pytest.raises(Problem, match="file_changed"):
        verify()
    assert len(calls) == 1
