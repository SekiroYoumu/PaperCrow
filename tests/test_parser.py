import io
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import ZipFile

import httpx

from papercrow import parsers


def test_cloud_signed_upload_mock(monkeypatch):
    archive = io.BytesIO()
    with ZipFile(archive, "w") as z:
        z.writestr("sample/full.md", "Figure 1. Example.")
        z.writestr("../other", "do not extract")
    requests = []

    def simulate(req):
        requests.append(req.method)
        if req.url.host == "mineru.net":
            assert req.headers["authorization"] == "Bearer test"
            if req.method == "POST":
                return httpx.Response(
                    200,
                    json={
                        "code": 0,
                        "data": {"file_urls": ["https://upload.invalid/1"], "batch_id": "x"},
                    },
                )
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "extract_result": [{"state": "done", "full_zip_url": "https://result.invalid/a"}]
                    },
                },
            )
        assert "authorization" not in req.headers
        if req.method == "PUT":
            assert req.read() == b"synthetic"
            return httpx.Response(200)
        return httpx.Response(200, content=archive.getvalue())

    monkeypatch.setattr(parsers, "mineru_key", lambda: "test")
    client = httpx.Client
    monkeypatch.setattr(
        parsers.httpx, "Client", lambda **kw: client(transport=httpx.MockTransport(simulate), **kw)
    )
    with TemporaryDirectory() as tmp:
        work = Path(tmp) / "work"
        work.mkdir()
        pdf = Path(tmp) / "fake.pdf"
        pdf.write_bytes(b"synthetic")
        text, meta = parsers.parse(pdf, work, "a", dict(parser="cloud", cloud_allow=["a"]))
        assert meta["totalChars"] == len(text)
        assert not (Path(tmp) / "other").exists()
        assert requests == ["POST", "PUT", "GET", "GET"]
