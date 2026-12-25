import json
import sqlite3
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx
import pytest

from papercrow.desk import Desk
from papercrow.source import Fixtures, MinerU, Problem, Zotero

LIB = "users/0"


def test_inspect_and_restart():
    desk = Desk(Fixtures())
    info = desk.inspect(LIB, "TRANS001")
    assert info["attachments"][0]["role"] == "translation"
    assert info["suggested_scope"] == ["MAIN0004", "SUPP0004"]
    first = desk.inspect(LIB, "POSITIVE", "SUPP0002", limit=2)
    second = desk.inspect(LIB, "POSITIVE", "SUPP0002", offset=first["next"])
    assert any(row.get("label") == "Fig S8" for row in second["entries"])
    for at in ("图 3b", "Fig. 3b", "quote:μm ×", "b3"):
        out = desk.read(parent="NEGATIVE", attachment="MAIN0001", at=at)
        assert out["view"] == "caption_only" and "before cycling" in out["text"]
        assert Desk(Fixtures()).read(out["evidence_id"]) == out
    assert "350" in desk.read(parent="POSITIVE", attachment="SUPP0002", at="表 S2")["text"]
    with pytest.raises(Problem, match="attachment_not_in_item"):
        desk.read(parent="NEGATIVE", attachment="SUPP0002", at="表 S2")


def test_replace():
    desk = Desk(Fixtures())
    item = desk.source.items["REPLACE1"][0]
    old = desk.read(parent="REPLACE1", attachment=item.key, at="Fig 3b")
    desk.source.items["REPLACE1"][0] = replace(item, text=item.text.replace("68%", "66%"))
    with pytest.raises(Problem, match="evidence_changed"):
        desk.read(old["evidence_id"])
    with pytest.raises(Problem, match="invalid_evidence"):
        desk.read("ev_made_up")


@pytest.fixture
def cache_dir():
    with TemporaryDirectory() as directory:
        yield Path(directory)


def test_real_layout(cache_dir):
    tmp_path = cache_dir
    pdf = tmp_path / "链接 file.pdf"
    pdf.write_bytes(b"fake")
    folder = tmp_path / "llm-for-zotero-mineru/42"
    (folder / "images").mkdir(parents=True)
    (folder / "images/one.png").touch()
    text = "# 试验 🐦\r\n\r\nα ≥ 4.5 μm\r\n\r\n图 3b. 压片后截面\r\n\r\n<!-- page 4 -->\r\n\r\n连续图注"
    (folder / "full.md").write_bytes(text.encode())
    meta = dict(
        totalChars=len(text) + 1,
        allFigures=[
            dict(caption="图 3b. 压片后截面", label="Figure 3b", path="images/one.png"),
            dict(caption="图 3b. 压片后截面", label="Figure 3b", path="../secret.png"),
        ],
    )
    (folder / "manifest.json").write_text(json.dumps(meta))
    db = sqlite3.connect(tmp_path / "llm-for-zotero-index.sqlite")
    db.execute(
        "create table documents(library_id,attachment_key,source_type,attachment_id,source_size,source_mtime)"
    )
    db.execute("insert into documents values(1,'LINK0001','mineru',1,0,0)")
    db.execute(
        "insert into documents values(9,'LINK0001','mineru',42,4,?)", (pdf.stat().st_mtime_ns // 10**6,)
    )
    db.commit()
    db.close()

    def respond(r):
        assert r.method == "GET" and "/api/groups/12/" in r.url.path
        if r.url.path.endswith("/children"):
            return httpx.Response(
                200,
                json=[
                    {
                        "data": dict(
                            key=key,
                            itemType="attachment",
                            parentItem=parent,
                            contentType="application/pdf",
                            title=title,
                        )
                    }
                    for key, parent, title in [
                        ("LINK0001", "PARENT01", "PDF"),
                        ("LINK0002", "PARENT01", "Article"),
                        ("LINK0003", "PARENT01", "中文译文"),
                        ("OTHER001", "PARENT02", "SI"),
                    ]
                ],
            )
        return httpx.Response(200, text=pdf.as_uri())

    desk = Desk(Zotero(MinerU(tmp_path, {"groups/12": 9}), transport=httpx.MockTransport(respond)))
    args = dict(library="groups/12", parent="PARENT01")
    info = desk.inspect(**args)
    assert info["suggested_scope"] is None
    assert [a["cache"] for a in info["attachments"]] == ["ready", "not_indexed", "not_indexed"]
    out = desk.read(**args, attachment="LINK0001", at="图 3b", context=1)
    assert out["image_refs"] == ["images/one.png"] and "page" not in out
    assert out["text"] == text[slice(*out["span"])] and "连续图注" in out["text"]
    assert out["nearby"][0]["text"] == "α ≥ 4.5 μm"
    (folder / "full.md").write_bytes(text.replace("截面", "断面").encode())
    with pytest.raises(Problem, match="evidence_changed"):
        desk.read(out["evidence_id"])
    (folder / "full.md").write_bytes(b"short")
    assert desk.inspect(**args)["attachments"][0]["cache"] == "length_mismatch"
    pdf.write_bytes(b"new")
    with pytest.raises(Problem, match="stale_pdf"):
        desk.read(out["evidence_id"])
