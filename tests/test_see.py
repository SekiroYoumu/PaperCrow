import asyncio
import base64
import json
import sys
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from PIL import Image
from reportlab.pdfgen.canvas import Canvas

from papercrow.see import figure
from papercrow.server import configure


def test_caption_only():
    meta, images = figure(configure({}), "users/0", "POSITIVE", "MAIN0002", "Fig 3b")
    assert meta["view"] == "caption_only" and not images


def test_inline_payload_is_not_searchable_and_preserves_offsets():
    from papercrow.evidence import Document
    from papercrow.source import Attachment

    image = "![](data:image/png;base64," + "A" * 9000 + ")"
    raw = "First." + image + "More.\n\n" + image + "\n\nFig. 2. Measured resistance."
    doc = Document("users/0", "POSITIVE", Attachment("MAIN0002", "main", "", text=raw))
    assert len(doc.blocks) == 3
    assert doc.locate("Fig 2").start == raw.index("Fig.")
    for b in doc.blocks:
        assert len(b.text) < 40 and b.text == raw[b.start : b.end]


def test_table_row_keeps_units_and_rejects_ambiguous_labels():
    from papercrow.evidence import Document
    from papercrow.see import table_row
    from papercrow.source import Attachment

    raw = "Table 2. Areal loading\n| sample | active (mg/cm2) | total (mg/cm2) |\n|--|--|--|\n| A1 | 12 | 16 |\n| A2 | 17 | 21 |"

    def select(text, label):
        doc = Document("users/0", "POSITIVE", Attachment("MAIN0002", "main", "", text=text))
        return table_row(doc, doc.blocks[0], label)

    row = select(raw, "A1")
    assert "active (mg/cm2)" in row and "total (mg/cm2)" in row and "12 | 16" in row and "A2" not in row
    assert not select(raw, "A")
    assert not select(raw + "\n\n* sample A1 after release", "A1")


def test_visual_stdio():
    async def run(root):
        path = root / "in" / "users" / "0" / "POSITIVE"
        path.mkdir(parents=True)
        for key in ("MAIN0002-main", "SUPP0002-si"):
            canvas = Canvas(str(path / (key + ".pdf")))
            canvas.drawString(60, 710, "Fig. 1. Same label, " + key)
            canvas.drawString(60, 480, "Table 2. Values in kPa")
            canvas.drawString(60, 450, "A: 300*")
            canvas.showPage()
            canvas.drawString(60, 700, "Table 2. Continued")
            canvas.drawString(60, 660, "* measured after release")
            canvas.save()
        config = root / "test.toml"
        config.write_text(
            'source="folder"\n[folder]\nroot='
            + json.dumps(str(root / "in"))
            + "\n[nest]\nroot="
            + json.dumps(str(root / "nest")),
            encoding="utf8",
        )
        params = StdioServerParameters(
            command=sys.executable,
            args=["-m", "papercrow.server"],
            env={"PAPERCROW_CONFIG": str(config), "PYTHONUTF8": "1"},
        )
        async with stdio_client(params) as io, ClientSession(*io) as s:
            await s.initialize()

            async def read(name="figure", **kw):
                res = await s.call_tool(name, dict(parent="POSITIVE", **kw))
                images = [base64.b64decode(x.data) for x in res.content[1:]]
                for data in images:
                    pix = Image.open(BytesIO(data))
                    assert pix.width > 150 and len(set(pix.tobytes())) > 1
                return json.loads(res.content[0].text), images

            result, imgs = await read("gallery", limit=2)
            assert len(imgs) == 1 and result["next"] == 2
            assert [row["image_index"] for row in result["items"]] == [0, 0]
            main, a = await read(attachment="MAIN0002", at="Fig 1")
            si, b = await read(attachment="SUPP0002", at="Fig 1")
            assert a != b and "SUPP0002" in si["caption"]
            assert (await read(attachment="SUPP0002", at="Fig 1", version=main["version"]))[0][
                "error"
            ] == "evidence_changed"
            amb, imgs = await read(attachment="MAIN0002", at="Table 2")
            assert not imgs and amb["choose_pages"] == [1, 2]
            meta, imgs = await read(attachment="MAIN0002", page=1, following=True)
            assert len(imgs) == 2 and meta["following"]["page"] == 2

    with TemporaryDirectory() as tmp:
        asyncio.run(run(Path(tmp)))


def test_supplement_number_aliases_only_match_captions(tmp_path):
    from papercrow.desk import Desk
    from papercrow.nest import Folder

    path = tmp_path / "users" / "0" / "POSITIVE"
    path.mkdir(parents=True)
    c = Canvas(str(path / "SUPP0002-si.pdf"))
    c.drawString(40, 640, "Supplementary Fig. 41 shows another condition.")
    c.showPage()
    c.drawString(40, 640, "Supplementary Figure 41. Measured samples.")
    c.save()
    desk = Desk(Folder(tmp_path))
    for tag in ("Supplementary Fig. 41", "Fig S41", "Fig 41"):
        result, imgs = figure(desk, "users/0", "POSITIVE", "SUPP0002", tag)
        assert imgs and result["page"] == 2
