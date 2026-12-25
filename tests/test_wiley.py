import base64
import json
import sqlite3
from contextlib import closing
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import ZipFile

import httpx
import pytest
from PIL import Image
from test_scout import desk_at

from papercrow import acquire, see, wiley
from papercrow.index import path_for
from papercrow.recall import recall
from papercrow.source import Problem

DOI = "10.1002/aenm.209900001"
TITLE = "Distribution of test particles in a synthetic electrode"
URL = wiley.HOST + "/action/downloadSupplement?doi=10.1002%2Faenm.209900001&file=aenm1234-test.docx"
META = dict(title=TITLE, authors=["Wu"], doi=DOI, year="2099")
DID = "a" * 64 + "/12345678-abcd-abcd-1234-123456789abc"


def make_docx(dest, external=False):
    buf = BytesIO()
    Image.new("RGB", (600, 300), (20, 25, 150)).save(buf, "PNG")
    with ZipFile(dest, "w") as z:
        z.writestr(
            "word/document.xml",
            f"""<w:document xmlns:w="w" xmlns:a="a" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">
        <w:body>
        <w:p><w:t>Supporting Information</w:t></w:p>
        <w:p><w:t>{TITLE}</w:t></w:p>
        <w:p><w:t>J. Wu, S. Li</w:t></w:p>
        <w:p><a:blip r:embed="rId17"/></w:p>
        <w:p><w:t>Figure S</w:t><w:t>3: Fluorine (a) and (b). &lt;script&gt;</w:t></w:p>
        <w:p><w:t>Figure S4: Caption without a drawing.</w:t></w:p>
        </w:body></w:document>""",
        )
        mode = 'TargetMode="External"' if external else ""
        z.writestr(
            "word/_rels/document.xml.rels",
            f'<Relationships><Relationship Type="rel/image" Id="rId17" Target="media/image9.png" {mode}/></Relationships>',
        )
        z.writestr("word/media/image9.png", buf.getvalue())
    return buf.getvalue()


def test_publisher_links_and_verification():
    def discover(body, status=200):
        with httpx.Client(
            transport=httpx.MockTransport(lambda r: httpx.Response(status, text=body))
        ) as api:
            return wiley.discover(api, DOI)

    link = f'<a href="{URL.replace("&", "&amp;")}">SI</a>'
    head = f'<meta name="citation_doi" content="{DOI}">'
    assert discover(head + link) == URL
    with pytest.raises(Problem, match="choose_publisher_file"):
        discover(head + link + link.replace("1234", "5678"))
    with pytest.raises(Problem, match="publisher_page_unverified"):
        discover(link)
    with pytest.raises(Problem, match="publisher_browser_required"):
        discover("", 403)
    for url in [
        URL.replace("advanced.", "other."),
        URL + "#bad",
        URL.replace("2099", "1999"),
        URL.replace("aenm1234", "../aenm1234"),
    ]:
        with pytest.raises(Problem, match="supplement_link_mismatch"):
            wiley.file_name(DOI, url)


def test_refuse_wrong_document_and_external_relationship():
    with TemporaryDirectory() as folder:
        path = Path(folder) / "a.docx"
        make_docx(path)
        with pytest.raises(Problem, match="si_title_mismatch"):
            wiley.figures(path, META | dict(title="Another unrelated paper"))
        with pytest.raises(Problem, match="author_unconfirmed"):
            wiley.figures(path, META | dict(authors=["Yang"]))
        make_docx(path, external=True)
        with pytest.raises(Problem, match="no_paired_figures"):
            wiley.figures(path, META)
        with pytest.raises(Problem, match="invalid_download_id"):
            wiley.obtain({"t3_downloads": folder}, DOI, Path(folder), URL, "../a.docx")


def test_staged_docx_reopen_and_display(monkeypatch):
    with TemporaryDirectory() as folder:
        root = Path(folder)
        dest = root / DID
        dest.parent.mkdir()
        image = make_docx(dest)
        desk = desk_at(folder)
        desk.scout["t3_downloads"] = folder
        monkeypatch.setattr(acquire, "crossref", lambda doi: [META])
        out = acquire.fetch(desk, DOI, "supplement", publisher_url=URL, download_id=DID)
        assert out["parse"] == "docx" and out["labels"] == ["Fig S3"]
        dest.unlink()
        desk = desk_at(folder)
        monkeypatch.setattr(acquire, "crossref", lambda doi: pytest.fail("already cached"))
        assert acquire.fetch(desk, DOI, "supplement")["parse"] == "reused"
        with closing(sqlite3.connect(path_for(desk.source, "users/0"))) as db, db:
            db.execute("CREATE TABLE papers (parent,title)")
            db.execute("CREATE TABLE metadata (parent,doi)")
            db.execute("INSERT INTO papers VALUES ('TEST0001',?)", (TITLE,))
            db.execute("INSERT INTO metadata VALUES ('TEST0001',?)", (DOI,))
        assert wiley.related(desk.source, "users/0", "TEST0001")[0]["attachment"] == out["attachment"]
        link = {k: out[k] for k in ("parent", "attachment", "library")}
        gallery, thumbs = see.gallery(desk, **link)
        assert len(thumbs) == 1 and gallery["items"][0]["width"] == 300
        args = dict(**link, at="Fig S3", version=out["sha256"])
        panel, _ = see.figure(desk, **(args | dict(at="Fig. S3a")))
        assert panel["at"] == "Fig S3" and panel["panel"] == "combined_figure"
        original = see.deliver(see.figure, desk, **args)
        assert base64.b64decode(original[1].data) == image and "display" not in json.loads(
            original[0].text
        )
        desk.source.settings["display"] = True
        result = see.deliver(see.figure, desk, **args)
        item = json.loads(result[0].text)
        assert item["relationship"] == "rId17" and item["source"] == URL
        assert desk.read(evidence_id=item["id"])["text"] == item["caption"]
        assert recall(desk.source, "Fluorine", library="local/0")["items"][0]["id"] == item["id"]
        assert Path(item["display"]["images"][0]).read_bytes() == image
        html = Path(item["display"]["html"]).read_text("utf-8")
        assert "&lt;script&gt;" in html and "<script>" not in html
        assert see.figure(desk, **args, region=[0, 0, 0.5, 1])[0]["width"] == 300
        with pytest.raises(Problem, match="evidence_changed"):
            see.figure(desk, **(args | dict(version="wrong")))
        next((root / "staged").rglob("*.docx")).write_bytes(b"replaced")
        with pytest.raises(Problem, match="evidence_changed"):
            desk.read(evidence_id=item["id"])
        assert acquire.fetch(desk, DOI, "supplement")["status"] == "staged_file_changed"
