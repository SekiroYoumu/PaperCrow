import asyncio
from tempfile import TemporaryDirectory

from test_recall import LIB, P, paper

from papercrow.locate import locate
from papercrow.server import configure
from papercrow.topics import fill, groups


def test_compare_distinct_measurements():
    desk = paper(
        "EIS was measured from 1 Hz to 1 MHz at 5 mV.\n\nResistance increased from 3 to 9 Ohm. After re-pressing, resistance decreased to 6 Ohm. However, it remained larger than initially."
    )
    q = "重新加压后的阻抗能恢复吗？"
    result = locate(desk, LIB, P, q)
    assert "6 Ohm" in result["hits"][0]["text"]
    assert "3 to 9" in result["also"][0]["text"]
    assert "also" not in locate(desk, LIB, P, q, detail="brief")
    assert "initially" in locate(desk, LIB, P, q, detail="passage")["hits"][0]["text"]
    assert (
        locate(paper("After re-pressing, resistance decreased to 6 Ohm."), LIB, P, q)["missing"]
        == "baseline_not_located"
    )


def test_cited_backfill_once():
    with TemporaryDirectory() as folder:
        desk = configure(dict(nest=dict(root=folder)))
        asyncio.run(desk.source.sync(LIB, "POSITIVE", desk.reader))
        calls = []

        async def complete(messages):
            calls.append(messages)
            return (
                '{"specific":{"text":"接触？","refs":["e0"]},"transferable":{"text":"网络？","refs":["e0"]}}',
                {},
            )

        desk.reader.model.complete = complete
        assert asyncio.run(fill(desk, LIB, "POSITIVE")) == "updated"
        assert asyncio.run(fill(desk, LIB, "POSITIVE")) == "reused"
        assert groups(desk.source, LIB)["review"] == ["POSITIVE"]
        assert len(calls) == 1


def test_informal_reloading_and_minus_sign():
    desk = paper("Pressure was measured at 30 MPa. After re-pressing, the cell recovered.")
    for q in ["电池又压了一遍", "循环以后再次加压", "再压一次"]:
        assert "re-pressing" in locate(desk, LIB, P, q)["hits"][0]["text"]
    out = locate(paper("Current was -2 mA. Current was 2 mA."), LIB, P, "current", limit=2)
    assert len(out["hits"]) == 2
