"""Original PDF pages before any parser, index or card has touched the paper."""

import base64
import hashlib
import json
from io import BytesIO

import pytest
from PIL import Image
from reportlab.pdfgen.canvas import Canvas

from papercrow import see
from papercrow.desk import Desk
from papercrow.nest import Nest
from papercrow.shelf import LIB, Catalog
from papercrow.source import Problem

PARENT = "SHELF001"


def paper(root, key, title="Main article", rgb=(1, 0, 0)):
    path = root / (key + ".pdf")
    c = Canvas(str(path), pagesize=(240, 320))
    c.drawString(12, 240, title)
    c.showPage()
    c.setFillColorRGB(*rgb)
    c.rect(40, 80, 160, 160, fill=1, stroke=0)
    c.drawString(40, 60, "Figure 3. Test color.")
    c.save()
    return dict(key=key, filename=path.name, title=title, path=str(path))


def shelf(root, *files):
    source = Catalog(root / "catalog")
    (source.folder / (PARENT + ".json")).write_text(json.dumps(dict(files=list(files))))
    return Nest(source, dict(root=root / "nest", parser="embedded"))


def test_page_skips_broken_copies_and_reuses_pixels_across_desks(tmp_path, monkeypatch):
    missing = paper(tmp_path, "MAIN0001")
    (tmp_path / missing["filename"]).unlink()
    corrupt = paper(tmp_path, "MAIN0002")
    (tmp_path / corrupt["filename"]).write_bytes(b"invalid")
    supplement = paper(tmp_path, "SUPP0001", "Supporting information", (0, 1, 0))
    usable = paper(tmp_path, "MAIN0003", "Untitled PDF")
    nest = shelf(tmp_path, missing, corrupt, supplement, usable)
    rendered = []
    raster = see.raster

    def count(*args):
        rendered.append(True)
        return raster(*args)

    def forbidden(*args):
        pytest.fail("a page request must not load or parse full text")

    monkeypatch.setattr(see, "raster", count)
    with monkeypatch.context() as patch:
        patch.setattr(nest, "originals", forbidden)
        patch.setattr(nest, "ingest", forbidden)
        meta, images = see.figure(Desk(nest), LIB, PARENT, page=2)
    assert meta["attachment"] == usable["key"] and meta["page"] == 2
    assert {g["reason"] for g in meta["gaps"]} == {"pdf_unavailable", "invalid_pdf"}
    assert meta["version"] == hashlib.sha256((tmp_path / usable["filename"]).read_bytes()).hexdigest()
    assert not nest.row(LIB, PARENT, usable["key"])
    image = Image.open(BytesIO(base64.b64decode(images[0].data)))
    assert image.getpixel((image.width // 2, image.height // 2)) == (255, 0, 0)

    item = next(i for i in nest.members(LIB, PARENT) if i.key == usable["key"])
    nest.ingest(LIB, PARENT, item)
    again, pixels = see.figure(Desk(nest), LIB, PARENT, item.key, page=2, version=meta["version"])
    assert again["version"] == meta["version"] and pixels == images and len(rendered) == 1
    paper(tmp_path, item.key, rgb=(0, 0, 1))
    with pytest.raises(Problem, match="evidence_changed"):
        see.figure(Desk(nest), LIB, PARENT, item.key, page=2, version=meta["version"])
    updated, pixels = see.figure(Desk(nest), LIB, PARENT, page=2)
    assert updated["version"] != meta["version"] and pixels != images and len(rendered) == 2
    shelf(tmp_path, supplement)
    with pytest.raises(Problem, match="attachment_not_in_item"):
        see.figure(Desk(nest), LIB, PARENT, item.key, page=2, version=updated["version"])


def test_explicit_attachment_and_version_are_binding(tmp_path):
    missing, broken, first = [paper(tmp_path, f"MAIN000{i}") for i in range(1, 4)]
    second = paper(tmp_path, "MAIN0004", rgb=(0, 0, 1))
    (tmp_path / missing["filename"]).unlink()
    (tmp_path / broken["filename"]).write_bytes(b"invalid")
    desk = Desk(shelf(tmp_path, missing, broken, first, second))
    for file, code in ((missing, "pdf_unavailable"), (broken, "invalid_pdf")):
        with pytest.raises(Problem, match=code):
            see.figure(desk, LIB, PARENT, file["key"], page=1)
    stamp = hashlib.sha256((tmp_path / second["filename"]).read_bytes()).hexdigest()
    with pytest.raises(Problem, match="evidence_changed"):
        see.figure(desk, LIB, PARENT, first["key"], page=1, version=stamp)
    found, images = see.figure(desk, LIB, PARENT, page=1, version=stamp)
    assert found["attachment"] == second["key"] and images
    with pytest.raises(Problem, match="evidence_changed"):
        see.figure(desk, LIB, PARENT, page=1, version="stale")
    with pytest.raises(Problem, match="invalid_pdf"):
        see.figure(desk, LIB, PARENT, page=1, version=hashlib.sha256(b"invalid").hexdigest())
    with pytest.raises(Problem, match="invalid_page"):
        see.figure(desk, LIB, PARENT, page=3)


def test_auto_page_never_substitutes_si_or_translation(tmp_path):
    files = [
        paper(tmp_path, "SUPP0001", "Supporting information"),
        paper(tmp_path, "TRAN0001", "Translation"),
    ]
    desk = Desk(shelf(tmp_path, *files))
    with pytest.raises(Problem, match="pdf_unavailable"):
        see.figure(desk, LIB, PARENT, page=2)
    meta, images = see.figure(desk, LIB, PARENT, "SUPP0001", page=2)
    assert meta["attachment"] == "SUPP0001" and meta["role"] == "supplement" and images
