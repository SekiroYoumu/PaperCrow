import asyncio
from dataclasses import replace
from tempfile import TemporaryDirectory

import pytest

from papercrow.desk import Desk
from papercrow.evidence import Document
from papercrow.index import build, path_for
from papercrow.intent import select
from papercrow.locate import locate
from papercrow.nest import Nest
from papercrow.reader import compact, is_overview
from papercrow.recall import recall
from papercrow.server import configure
from papercrow.source import Attachment, Fixtures, Problem, Zotero

LIB = "users/0"
P = "NOSI0001"


def paper(text):
    src = Fixtures()
    src.items[P] = [replace(src.items[P][0], text=text)]
    return Desk(src)


@pytest.mark.parametrize(
    "left,right,first,second",
    [
        ("成型压力", "运行堆压", "The forming pressure was 300 MPa.", "Stack pressure was 4 MPa."),
        (
            "活性物质载量",
            "复合电极总载量",
            "Active material loading was 8 mg.",
            "Total loading of the composite electrode was 10 mg.",
        ),
        (
            "本征电导率",
            "电极有效电导率",
            "Intrinsic ionic conductivity was 5 mS/cm.",
            "Effective electrode conductivity was 0.5 mS/cm.",
        ),
        ("电池电压", "正极电势", "Cell voltage was 2.9 V.", "Cathode potential was 3.5 V vs Li."),
        (
            "材料本征模量",
            "电极等效模量",
            "The intrinsic elastic modulus was 20 GPa.",
            "The effective electrode modulus was 5 GPa.",
        ),
        (
            "长循环倍率",
            "多倍率性能",
            "After 500 cycles at 1 C the retention was 98%.",
            "Rate capability at different rates was measured up to 5 C.",
        ),
    ],
)
def test_subject_and_condition(left, right, first, second):
    desk = paper(second + "\n\n" + first)
    for q, expected in [(left, first), (right, second)]:
        hit = locate(desk, LIB, P, q)["hits"][0]
        assert hit["text"] == expected
        assert desk.read(evidence_id=hit["id"])["text"] == expected


def test_ambiguity_and_budget():
    desk = paper(
        "At a stack pressure of 7 MPa, the pellet did not crack. The pouch cell operated at a stack pressure of 4 MPa."
    )
    result = locate(desk, LIB, P, "运行堆压")
    assert result["check"] == "multiple_pressures"
    assert len(result["hits"]) == 2 and "not crack" in result["hits"][0]["text"]
    small = locate(desk, LIB, P, "运行堆压", budget=200)
    assert len(compact(small)) <= 200 and small["status"] == "needs_budget"
    assert locate(desk, LIB, P, "unobtainium")["status"] == "no_match_in_search"
    with pytest.raises(Problem):
        locate(desk, LIB, P, "pressure", attachments=["MISSING1"])


def test_requested_property_over_context():
    desk = paper(
        "Rietveld refinement was performed on the powder. The initial model has space group F-43m."
    )
    result = locate(desk, LIB, P, "精修所用的初始参考结构属于哪个空间群？")
    assert "F-43m" in result["hits"][0]["text"]
    desk = paper("The training error was low. The validation set was held out.")
    assert "validation" in locate(desk, LIB, P, "训练时用了哪种验证？")["hits"][0]["text"]


def test_table_row_and_notes():
    table = "Table S2. Lots\n| Lot | Force / N |\n|---|---|\n| Red | 100 |\n| Blue | 150* |\n* Only after cooling."
    desk = paper(table)
    hit = locate(desk, LIB, P, "Blue")["hits"][0]
    assert "Force / N" in hit["text"] and "Only after cooling" in hit["text"]
    assert "Red" not in hit["text"] and desk.read(evidence_id=hit["id"])["text"] == table


def test_scientific_units_and_bilingual_hints():
    text = r"The pixel width was $3 1 . 2 5 \mathrm { n m }$, while slice thickness was 150 nm."
    desk = paper(text)
    hit = locate(desk, LIB, P, "层间距离", keywords=["slice thickness"])["hits"][0]
    assert hit["text"] == text
    with pytest.raises(Problem, match="invalid_keywords"):
        locate(desk, LIB, P, "a", keywords=[""] * 9)
    html = "Table 1. Material\n<table><tr><th>Fuel</th><th>Price</th></tr><tr><td>Gas</td><td>5</td></tr><tr><td>Coal</td><td>4</td></tr></table>\n* dry only"
    html = html.replace("Material", "Material including coal and gas")
    desk = paper(html)
    hit = locate(desk, LIB, P, "coal")["hits"][0]
    assert "Price" in hit["text"] and "dry only" in hit["text"] and "Gas" not in hit["text"]
    assert desk.read(evidence_id=hit["id"])["text"] == html


def test_raw_path_including_si():
    a = Attachment("MAIN0001", "main", "", text="Training error was low.\n\nCycling stability improved.")
    b = Attachment(
        "SUPP0001",
        "supplement",
        "",
        text="However, validation error was high.\n\nGood cycling stability.",
    )
    docs = [Document(LIB, P, x) for x in (a, b)]
    noisy = [d.blocks[1].eid for d in docs]
    got = select(docs, "验证误差", 60, "verify", noisy, [["验证误差", "cycling stability"]])
    assert [x.text for x in got] == [d.blocks[0].text for d in docs]


def test_overview_is_not_a_claim():
    assert is_overview("能不能用一句话说说这篇文章主要解决了什么问题？")
    assert is_overview("Quick overview of this paper?")
    assert not is_overview("概括一下这篇论文的训练集怎么划分？")
    desk = configure({})
    assert (
        asyncio.run(desk.reader.ask(LIB, P, ["MAIN0003"], "有什么方法能借鉴？"))["intent"] == "explore"
    )


class Library(Zotero):
    def __init__(self):
        self.items = {
            P: [
                Attachment("MAIN0001", "main", "", text="No special terms."),
                Attachment("SUPP0001", "supplement", "", text="Figure S4. Tracer diffusion by NMR."),
            ],
            "OTHERS01": [
                Attachment(
                    "MAIN0002",
                    "main",
                    "",
                    text="Conductivity after annealing. Tracer diffusion at low temperature.",
                )
            ],
            "MISSING1": [Attachment("MAIN0003", "candidate", "", state="not_indexed")],
        }

    def inventory(self, lib):
        return {
            key: dict(
                files=files, title="Unrelated title", date="", collections=[] if key == P else ["a", "b"]
            )
            for key, files in self.items.items()
        }

    def fetch(self, lib, parent, keys=None):
        return self.items[parent]


def test_shelf_lifecycle():
    with TemporaryDirectory() as tmp_path:
        check_shelf(tmp_path)


def check_shelf(tmp_path):
    src = Library()
    nest = Nest(src, dict(root=tmp_path))
    with pytest.raises(Problem, match="index_required"):
        recall(nest, "核磁")
    nest.originals = src.fetch
    assert build(nest) == dict(parents=3, files={"ready": 3, "not_indexed": 1})
    item = recall(nest, "核磁")["items"][0]
    assert item["role"] == "supplement" and item["at"] == "Fig S4"
    assert not recall(nest, "核磁", role="main")["items"]
    assert recall(nest, "自扩散", keywords=["tracer diffusion"], role="supplement")["items"][0] == item
    assert "NMR" in Desk(nest).read(evidence_id=item["id"])["text"]
    assert not recall(nest, 'nonexistent " OR - ()')["items"]
    assert not recall(nest, "unobtainium", mode="associate")["items"]
    assert len(recall(nest, "扩散", mode="associate")["items"]) == 2
    first = recall(nest, mode="discover", seed=23, limit=2)
    rest = recall(nest, mode="discover", seed=23, offset=first["next"])
    rows = first["items"] + rest["items"]
    assert {r["parent"] for r in rows} == set(src.items) and len(rows) == 3
    assert any(not r["readable"] for r in rows)
    src.items[P][1] = replace(src.items[P][1], text="Changed.")
    with pytest.raises(Problem, match="evidence_changed"):
        Desk(nest).read(evidence_id=item["id"])
    src.items = {}
    with pytest.raises(Problem, match="no_papers"):
        build(nest)
    assert path_for(nest, LIB).exists() and recall(nest, "核磁")["items"][0] == item
