import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest
from reportlab.pdfgen.canvas import Canvas

from papercrow.desk import Desk
from papercrow.nest import Nest
from papercrow.reader import MockReader, Reading
from papercrow.shelf import LIB, Catalog, Shelf
from papercrow.source import Problem


def document(file, text):
    page = Canvas(str(file))
    page.drawString(72, 730, "Abstract. A fictional study of particle contact during pressing.")
    page.drawString(72, 670, text)
    page.save()
    return dict(
        key=file.stem,
        path=str(file),
        filename=file.name,
        title="Main article" if "MAIN" in file.name else "Supporting information",
    )


def test_one_job_per_version_and_si_resume():
    with TemporaryDirectory() as tmp:
        root = Path(tmp)
        source = Catalog(root / "catalog")
        nest = Nest(source, dict(root=root, parser="embedded"))
        shelf = Shelf(nest)
        key = "PARENT01"
        main = document(root / "MAIN0001.pdf", "At 40 C the speed was 220 rpm.")
        (source.folder / (key + ".json")).write_text(
            json.dumps(dict(files=[main], title="Test", date="2025", collections=[]))
        )
        shelf.enqueue(key, "1")

        class Count(MockReader):
            calls = 0

            async def complete(self, messages):
                self.calls += 1
                return await super().complete(messages)

        model = Count()
        reader = Reading(nest, model)
        with ThreadPoolExecutor(2) as pool:
            assert sum(bool(x) for x in pool.map(lambda _: shelf.run(key, reader), range(2))) == 1
        card = nest.card(LIB, key)
        eid = card["summary"]["refs"][0]
        assert model.calls == 1
        si = document(root / "SUPP0001.pdf", "The control speed was 170 rpm.")
        (source.folder / (key + ".json")).write_text(
            json.dumps(dict(files=[main, si], title="Test", date="2025", collections=[]))
        )
        with pytest.raises(Problem, match="card_stale"):
            nest.card(LIB, key)
        shelf.enqueue(key, "2")
        with closing(nest.connect()) as db, db:
            db.execute("UPDATE jobs SET state='running'")
        recovered = Shelf(nest)
        assert recovered.next("") == key
        assert recovered.run(key, reader)["files"]["MAIN0001"] == "reused"
        assert model.calls == 2 and len(nest.card(LIB, key)["supplements"]) == 1
        assert Desk(nest).read(evidence_id=eid)
        document(root / "MAIN0001.pdf", "Revised sample at 140 rpm.")
        with pytest.raises(Problem, match="evidence_changed"):
            Desk(nest).read(evidence_id=eid)
        shelf.enqueue(key, "3")
        shelf.run(key, reader)
        assert model.calls == 3
        with pytest.raises(Problem, match="evidence_changed"):
            Desk(nest).read(evidence_id=eid)


def test_direct_mineru_anchor_survives_exact_import_only():
    from dataclasses import replace

    from papercrow.evidence import Document

    with TemporaryDirectory() as tmp:
        root = Path(tmp)
        source = Catalog(root / "catalog")
        key = "PARENT01"
        main = document(root / "MAIN0001.pdf", "At 40 C the speed was 220 rpm.")
        (source.folder / (key + ".json")).write_text(json.dumps(dict(files=[main])))

        class Cache:
            text = "A verified direct passage."

            def load(self, lib, item, pdf):
                return replace(item, stamp="54/2048/123456", text=self.text, manifest={}, folder=root)

        cache = Cache()
        nest = Nest(source, dict(root=root, parser="embedded"), cache)
        item = nest.members(LIB, key)[0]
        direct = Document(LIB, key, nest.originals(LIB, key)[0]).blocks[0].eid
        nest.ingest(LIB, key, item)
        assert Desk(nest).read(evidence_id=direct)["text"] == cache.text
        cache.text = "Different content same stamp"
        nest.ingest(LIB, key, item)
        with pytest.raises(Problem, match="evidence_changed"):
            Desk(nest).read(evidence_id=direct)
