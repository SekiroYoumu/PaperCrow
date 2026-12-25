"""Build from a clean dependency target only. Never package a development venv or profile."""

import asyncio
import hashlib
import importlib.metadata
import json
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import ZIP_DEFLATED, ZIP_STORED, ZipFile

BASE = Path(__file__).resolve().parents[1]
CACHE = BASE / ".local" / "seventh"
DEPS = CACHE / "deps-pdfium"
PYTHON = "4acbed6dd1c744b0376e3b1cf57ce906f9dc9e95e68824584c8099a63025a3c3"
SOURCE = BASE / "zotero"
OUT = BASE / "dist"


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def runtime():
    zipfile = CACHE / "python.zip"
    if sha(zipfile) != PYTHON:
        raise ValueError("Expected Windows x64 CPython 3.12.10 embeddable distribution")
    versions = sorted(
        f"{d.name}=={d.version}" for d in importlib.metadata.distributions(path=[str(DEPS)])
    )
    if versions != (BASE / "bench" / "windows-runtime.txt").read_text().splitlines():
        raise ValueError("Check runtime manifest")
    with ZipFile(CACHE / "engine.zip", "w", ZIP_DEFLATED, compresslevel=5) as archive:
        with ZipFile(zipfile) as src:
            for name in src.namelist():
                if not name.endswith(("._pth", ".cat")):
                    archive.writestr(name, src.read(name))
        archive.writestr("python312._pth", "python312.zip\n.\nLib\nLib\\win32\nLib\\win32\\lib\n")
        for file in DEPS.rglob("*"):
            path = file.relative_to(DEPS)
            if not file.is_file() or any(
                part in ("__pycache__", "tests", "test", "mupdf-devel") for part in path.parts
            ):
                continue
            if file.name in ("RECORD", "direct_url.json", ".lock", "uv_cache.json") or file.suffix in (
                ".exe",
                ".pyc",
                ".chm",
                ".pth",
                ".bat",
                ".cmd",
            ):
                continue
            if path.parts[0] == "pywin32_system32":
                archive.write(file, file.name)
                continue
            if path.parts[0] in ("Scripts", "win32com", "win32comext", "pythonwin", "adodbapi", "isapi"):
                continue
            if path.parts[0] == "win32" and file.name not in (
                "win32cred.pyd",
                "pywintypes.py",
                "win32api.pyd",
                "win32con.py",
                "_win32sysloader.pyd",
                "win32job.pyd",
                "win32timezone.py",
            ):
                continue
            archive.write(file, "Lib/" + path.as_posix())
        for file in (BASE / ".local" / "library-client").iterdir():
            if file.name in (
                "PaperCrowLibrary.exe",
                "Microsoft.Web.WebView2.Core.dll",
                "Microsoft.Web.WebView2.WinForms.dll",
                "WebView2Loader.dll",
            ):
                archive.write(file, file.name)
        if "PaperCrowLibrary.exe" not in archive.namelist():
            raise ValueError("Run python -m bench.build_library first")
        with ZipFile(BASE / ".local" / "library-client" / "sdk.nupkg") as sdk:
            for n in sdk.namelist():
                if "license" in n.lower() or "notice" in n.lower():
                    archive.writestr("WebView2-" + Path(n).name, sdk.read(n))


async def tool_catalog():
    """Generate the exact MCP schemas from an empty, unpaired build profile."""
    from papercrow.bridge import tool_profile
    from papercrow.home import Home
    from papercrow.pairing import save_json

    catalog = {}
    with TemporaryDirectory() as folder:
        root = Path(folder)
        save_json(root / "context.json", dict(data=folder, library=1))
        home = Home(root)
        uid = "0" * 32
        for online in (False, True):
            for write in (False, True):
                home.grants[uid] = dict(id=uid, project="", delegate=False, online=online, write=write)
                result = await home.dispatch(uid, dict(op="list"))
                catalog[tool_profile(online, write)] = result["tools"]
    return json.dumps(catalog, ensure_ascii=False, separators=(",", ":")).encode("utf8")


def build():
    OUT.mkdir(exist_ok=True)
    version = json.loads((SOURCE / "manifest.json").read_text(encoding="utf8"))["version"]
    target = OUT / f"PaperCrow-{version}-win64.xpi"
    engine = CACHE / "engine.zip"
    with ZipFile(engine) as archive:
        runtime_files = {
            name: hashlib.sha256(archive.read(name)).hexdigest()
            for name in archive.namelist()
            if not name.endswith("/")
        }
    catalog = asyncio.run(tool_catalog())
    catalog_path = "papercrow/tool-catalog.json"
    code = {catalog_path: hashlib.sha256(catalog).hexdigest()}
    with ZipFile(target, "w", ZIP_DEFLATED) as xpi:
        for filename in [
            "manifest.json",
            "bootstrap.js",
            "preferences.xhtml",
            "preferences.css",
            "theme.css",
            "crow.svg",
            "crow-night.svg",
            "crow-paper.svg",
            "crow-paper-16.svg",
            "crow-roost.svg",
            "crow-roost-16.svg",
            "locale/en-US/papercrow.ftl",
            "locale/zh-CN/papercrow.ftl",
        ]:
            xpi.write(SOURCE / filename, filename)
        for name in ("LICENSE", "THIRD_PARTY.md"):
            xpi.write(BASE / name, name)
        xpi.write(engine, "engine.zip", compress_type=ZIP_STORED)
        xpi.writestr("app/" + catalog_path, catalog)
        for pattern in ("*.py", "samples/*.md"):
            for path in sorted((BASE / "papercrow").glob(pattern)):
                name = path.relative_to(BASE).as_posix()
                code[name] = sha(path)
                xpi.write(path, "app/" + name)
        xpi.writestr("engine.sha256", sha(engine))
        xpi.writestr("files.json", json.dumps(dict(engine=runtime_files, code=code)))
    print(target, target.stat().st_size, sha(target))


if __name__ == "__main__":
    if "--runtime" in sys.argv:
        runtime()
    build()
