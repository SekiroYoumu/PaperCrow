"""Independent parser adapters. Only the explicitly selected cloud path can upload."""

import os
import subprocess
import time
from pathlib import Path
from urllib.parse import urlsplit
from zipfile import BadZipFile, ZipFile

import httpx

from .credentials import mineru_key, stored
from .source import Problem


def cloud(pdf, work, timeout, *, managed=False):
    key = stored("mineru") if managed else mineru_key()
    if not key:
        raise Problem("mineru_key_missing")
    api = "https://mineru.net/api/v4"
    headers = {"Authorization": "Bearer " + key}
    deadline = time.monotonic() + timeout
    with httpx.Client(trust_env=False, timeout=30) as c:

        def result(r):
            r.raise_for_status()
            obj = r.json()
            if obj.get("code") != 0:
                raise Problem("cloud_rejected")
            return obj["data"]

        data = result(
            c.post(
                api + "/file-urls/batch",
                headers=headers,
                json={"files": [{"name": "input.pdf"}], "model_version": "pipeline"},
            )
        )
        url = data["file_urls"][0]
        if urlsplit(url).scheme != "https":
            raise Problem("unsafe_upload")
        with pdf.open("rb") as f:
            c.put(url, content=f, headers={"Content-Length": str(pdf.stat().st_size)}).raise_for_status()
        while time.monotonic() < deadline:
            info = result(c.get(api + "/extract-results/batch/" + data["batch_id"], headers=headers))[
                "extract_result"
            ][0]
            if info["state"] == "failed":
                raise Problem("cloud_parse_failed")
            if info["state"] == "done":
                break
            time.sleep(2)
        else:
            raise Problem("parser_timeout")
        url = info["full_zip_url"]
        if urlsplit(url).scheme != "https":
            raise Problem("unsafe_download")
        archive = work / "output.zip"
        with c.stream("GET", url) as r, archive.open("wb") as f:
            r.raise_for_status()
            for chunk in r.iter_bytes():
                f.write(chunk)
                if f.tell() > 100_000_000:
                    raise Problem("archive_too_large")
        with ZipFile(archive) as z:
            files = [e for e in z.infolist() if Path(e.filename).name == "full.md"]
            if len(files) != 1 or files[0].file_size > 32_000_000:
                raise Problem("invalid_archive")
            (work / "full.md").write_bytes(z.read(files[0]))


def parse(pdf, work, identity, settings):
    backend = settings.get("parser", "off")
    timeout = settings.get("timeout", 300)
    try:
        if backend == "embedded":
            from . import pdf as native

            with native.document(pdf) as book:
                pages = ["\n\n".join(native.blocks(page)) for page in book]
            if not any(pages):
                raise Problem("ocr_required")
            text = "\n\n".join(f"# PDF {i}\n\n{page}" for i, page in enumerate(pages, 1) if page)
            return text, {"totalChars": len(text.encode("utf-16-le")) // 2, "pages": len(pages)}
        if backend == "local":
            # Explicit CLI, never shell interpolation, no inherited remote service configuration.
            env = {
                k: v
                for k, v in os.environ.items()
                if not k.upper().startswith(("MINERU_", "PAPERCROW_"))
            }
            env["MINERU_HOME"] = str(work.parent.parent / "mineru")
            env["PYTHONUTF8"] = "1"
            subprocess.run(
                [
                    settings.get("executable", "mineru-kit"),
                    "parse",
                    str(pdf.resolve()),
                    "--tier",
                    "flash",
                    "--disable-image-analysis",
                    "-o",
                    str(work / "full.md"),
                ],
                env=env,
                timeout=timeout,
                check=True,
                cwd=work,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        elif backend == "cloud":
            if identity not in settings.get("cloud_allow", []):
                raise Problem("cloud_scope_denied")
            cloud(pdf, work, timeout, managed=settings.get("managed") is True)
        else:
            raise Problem("parser_disabled")
        text = (work / "full.md").read_bytes().decode("utf8")
        if not text.strip():
            raise Problem("empty_text")
        return text, {"totalChars": len(text.encode("utf-16-le")) // 2}
    except subprocess.TimeoutExpired:
        raise Problem("parser_timeout") from None
    except (
        OSError,
        httpx.HTTPError,
        ValueError,
        KeyError,
        IndexError,
        TypeError,
        BadZipFile,
        subprocess.CalledProcessError,
    ):
        raise Problem("parser_failed") from None
