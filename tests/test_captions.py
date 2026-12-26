"""A mention may be evidence for a discussion, never for the location of a figure."""

import json
from dataclasses import replace

import pytest
from reportlab.pdfgen.canvas import Canvas

from papercrow import see
from papercrow.captions import caption, entries, mentions
from papercrow.desk import Desk
from papercrow.nest import fingerprint
from papercrow.source import Fixtures, Problem

ARGS = dict(library="users/0", parent="POSITIVE")


def fixture(tmp_path, pages, cache=""):
    source = Fixtures()
    pdf = tmp_path / "paper.pdf"
    c = Canvas(str(pdf))
    for lines in pages:
        for i, line in enumerate(lines):
            c.drawString(32, 740 - i * 20, line)
        c.showPage()
    c.save()
    item = replace(source.items["POSITIVE"][0], pdf=pdf, text=cache)
    source.items["POSITIVE"] = [replace(item, stamp=fingerprint(item))]
    return Desk(source)


def test_caption_detection_and_footer_boundaries():
    text = (
        "As shown in\r\nFig. 10. The measured data follow.\r\n"
        "Fig. 11 represents a comparison of the signals.\r\n"
        "Supplementary Fig. 1a shows a spectrum.\r\n"
        "Figure 12. Measured intensity\r\nat low temperature.\r\n"
        "12345, 2024, 3, Downloaded from https://example.org\r\n"
        "Table 1\r\nList of all measurements.\r\n"
        "Science Letters 123 (2025) 102101\r\n15"
    )
    assert list(entries(text)) == [
        ("Fig 12", "Figure 12. Measured intensity\r\nat low temperature.", text.index("Figure 12")),
        ("Table 1", "Table 1\r\nList of all measurements.", text.index("Table 1")),
    ]
    assert mentions(text) == ("Fig 10", "Fig 11", "Fig S1", "Fig 12", "Table 1")
    assert mentions("如图3所示，补充图 S4b 和表2给出对照。") == ("Fig 3", "Fig S4", "Table 2")
    assert mentions("Figures 3 and 4") == ("Fig 3",)
    assert caption("Fig. 6. Effect of size.", previous="These matrices reveal x and") == "Fig 6"
    assert not caption("Fig. 6. Next we test flow.", previous="as shown in")
    assert not caption("Fig. 2 clearly indicates a difference in intensity.")
    assert not caption("Fig. 2b and c compare the spectra.")
    assert caption("图 3. 接触网络") == "Fig 3"
    assert caption("Supplementary Fig.\n2: Interface map") == "Fig S2"


def test_gallery_combines_index_and_pdf_without_turning_mentions_into_captions(tmp_path):
    mention = "Fig. 3 represents a detailed analysis of contact networks."
    measured = "Fig. 3. Contact networks at two pressures."
    desk = fixture(
        tmp_path,
        [["Fig. 1. Measured spectrum.", mention], ["(scanned page)"], [measured]],
        "# PDF 1\n\n" + mention + "\n\n# PDF 2\n\nFig. 2. Map.\n\n# PDF 3\n\n" + measured,
    )
    meta, images = see.gallery(desk, **ARGS, thumbnails=False, limit=32)
    assert not images and not meta["gaps"]
    assert [(i["page"], i["at"]) for i in meta["items"]] == [(1, "Fig 1"), (2, "Fig 2"), (3, "Fig 3")]
    for item in meta["items"]:
        result, images = see.figure(
            desk, **ARGS, at=item["at"], attachment=item["attachment"], version=item["version"]
        )
        assert images and item["page"] == result["page"]
        assert item["preview"] == result["caption"]
    assert desk.read(evidence_id=result["id"])["text"] == measured
    assert desk.read(evidence_id=result["discussion"][0]["id"])["text"] == mention
    assert desk.read(**ARGS, attachment=item["attachment"], at="Fig 3")["text"] == measured
    wrong, images = see.figure(desk, **ARGS, at="Fig 3", page=1)
    assert images and wrong["warning"] == "label_not_verified_on_page"
    assert wrong["choose_pages"] == [3] and wrong["mentioned_on"] == [1]
    assert "id" not in wrong and "caption" not in wrong
    with pytest.raises(Problem, match="evidence_changed"):
        see.figure(desk, **ARGS, at="Fig 2", version="outdated")


def test_render_once_per_page_across_offsets_and_text_only_never_renders(tmp_path, monkeypatch):
    pages = [["Fig. 1. Red.", "Fig. 2. Green.", "Table 1. Blue."], ["Fig. 3. Yellow."]]
    desk = fixture(tmp_path, pages)
    first, images = see.gallery(desk, **ARGS, limit=2)
    assert [r["image_index"] for r in first["items"]] == [0, 0] and len(images) == 1
    second, images = see.gallery(desk, **ARGS, offset=first["next"], limit=2)
    assert len(images) == 1 and second["next"] is None
    assert second["items"][0]["thumbnail_offset"] == 0
    assert second["items"][1]["image_index"] == 0
    monkeypatch.setattr(see, "raster", lambda *a: pytest.fail("text directory rendered a page"))
    directory, images = see.gallery(desk, **ARGS, thumbnails=False, full_caption=True, limit=32)
    assert [r["caption"] for r in directory["items"]] == pages[0] + pages[1]
    assert not images


def test_full_caption_expands_beyond_short_preview_without_pdf_footer(tmp_path):
    lines = [
        "Fig. 1. A distribution of particle sizes at different solid loadings.",
        "These examples compare the measured sizes with the model,",
        "and distinguish small and large particles in two colors.",
    ]
    desk = fixture(tmp_path, [lines + ["Science Letters 123 (2025) 102101", "1"]])
    directory, _ = see.gallery(desk, **ARGS, thumbnails=False)
    short = directory["items"][0]["preview"]
    assert short.endswith("…") and len(short) <= 111
    expanded, _ = see.gallery(desk, **ARGS, thumbnails=False, full_caption=True)
    plate, _ = see.figure(desk, **ARGS, at="Fig 1")
    assert expanded["items"][0]["caption"] == plate["caption"] == "\n".join(lines)


def test_report_missing_and_repeated_numbers_with_separate_discussion_pages(tmp_path):
    desk = fixture(
        tmp_path,
        [["Fig. 2. Spectrum."], ["Fig. 3 shows the blue point."], ["Fig. 4. Line."], ["Fig. 4. Map."]],
    )
    result, _ = see.gallery(desk, **ARGS, thumbnails=False)
    gap, duplicate = result["gaps"]
    assert gap["reason"] == "missing_label" and gap["at"] == "Fig 3"
    assert gap["candidate_pages"] == [1, 2, 3] and gap["mentioned_on"] == [2]
    assert duplicate["reason"] == "duplicate_label" and duplicate["choose_pages"] == [3, 4]
    ambiguous, images = see.figure(desk, **ARGS, at="Fig 4")
    assert not images and ambiguous["choose_pages"] == [3, 4]
    assert "id" not in ambiguous and "caption" not in ambiguous
    resolved, _ = see.figure(desk, **ARGS, at="Fig 4", page=4)
    assert resolved["caption"] == "Fig. 4. Map."
    missing, images = see.figure(desk, **ARGS, at="Fig 3")
    assert not images and missing["mentioned_on"] == [2] and missing["view"] == "label_not_located"


def test_same_si_label_requires_choice_of_attachment_and_version(tmp_path, monkeypatch):
    desk = fixture(tmp_path, [["Figure S1. Measured signal."]])
    item = desk.source.items["POSITIVE"][0]
    files = [replace(item, key=key, role="supplement") for key in ("SUPP0001", "SUPP0002")]
    desk.source.items["POSITIVE"] = files
    with monkeypatch.context() as patch:
        patch.setattr(see, "raster", lambda *a: pytest.fail("rendered before attachment choice"))
        result, images = see.figure(desk, **ARGS, at="Fig S1")
    assert not images and result["view"] == "ambiguous_label"
    assert {c["attachment"] for c in result["choices"]} == {i.key for i in files}
    for choice in result["choices"]:
        selected, images = see.figure(
            desk, **ARGS, at="Fig S1", attachment=choice["attachment"], version=choice["version"]
        )
        assert images and selected["attachment"] == choice["attachment"]


def test_only_matching_supplement_is_rendered(tmp_path):
    desk = fixture(tmp_path, [["Fig. S2. Measured sizes."]])
    item = desk.source.items["POSITIVE"][0]
    other = tmp_path / "other.pdf"
    canvas = Canvas(str(other))
    canvas.drawString(40, 740, "Fig. S2 represents a comparison.")
    canvas.save()
    desk.source.items["POSITIVE"] = [
        replace(item, key="SUPP0001", role="supplement", pdf=other),
        replace(item, key="SUPP0002", role="supplement"),
    ]
    selected, images = see.figure(desk, **ARGS, at="Fig S2")
    assert images and selected["attachment"] == "SUPP0002" and selected["version"] == item.stamp


def test_duplicate_on_same_page_can_still_be_inspected_without_false_evidence(tmp_path):
    desk = fixture(tmp_path, [["Fig. 1. A network.", "Fig. 1. A second network."]])
    directory, images = see.gallery(desk, **ARGS)
    assert len(images) == 1 and directory["gaps"][0]["reason"] == "duplicate_label"
    sheet, images = see.figure(desk, **ARGS, at="Fig 1", page=1)
    assert images and sheet["warning"] == "ambiguous_label_on_page"
    assert "id" not in sheet and "caption" not in sheet


def test_invalid_range_includes_bounded_retry(tmp_path):
    desk = fixture(tmp_path, [["Fig. 1. A signal."]])
    for tool, args, key, value in [
        (see.gallery, {"limit": 9}, "limit", 8),
        (see.gallery, {"limit": 33, "thumbnails": False}, "limit", 32),
        (see.gallery, {"offset": -1}, "offset", 0),
        (see.figure, {"page": 3}, "page", 1),
        (see.figure, {"page": 1, "edge": 51}, "edge", 400),
    ]:
        error = json.loads(see.deliver(tool, desk, **ARGS, **args)[0].text)
        assert error["parameter"] == key and error["retry_with"] == {key: value}
        retry = args | error["retry_with"]
        assert "error" not in json.loads(see.deliver(tool, desk, **ARGS, **retry)[0].text)
