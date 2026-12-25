"""Plugin-owned OpenURL retrieval. Only sign-in belongs to the researcher."""

import hashlib
import os
import re
import shutil
import subprocess
import time
from pathlib import Path
from urllib.parse import parse_qsl, quote, urlencode, urlsplit

from .source import Problem

TSINGHUA = "https://tsinghua-primo.hosted.exlibrisgroup.com.cn/primo-explore/openurl?institution=86THU&vid=86THU"
NAV = "https://ecollection.lib.tsinghua.edu.cn/databasenav/"
TLINK = "https://tlink.lib.tsinghua.edu.cn/go?url=https://pubs.acs.org/doi/"
DOWNLOAD = re.compile(r"[0-9a-f]{64}/[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
MAX = 120_000_000

# Only fall back on an unsuccessful search. Do not bypass identity checks, rate
# limits, or a disabled Zotero connection by quietly selecting a different file.
FALLBACK = {
    "no_authorized_copy",
    "login_required",
    "access_denied",
    "provider_unavailable",
    "provider_timeout",
    "provider_not_configured",
}


def resolver(settings):
    base = settings.get("openurl", "")
    if not base:
        raise Problem("library_not_configured")
    try:
        parsed = urlsplit(base)
        if (
            parsed.scheme != "https"
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.fragment
            or "\\" in base
            or re.search(r"\s|;jsessionid", base, re.I)
            or any(
                k.lower() not in ("vid", "institution", "lang", "institution_id")
                for k, _ in parse_qsl(parsed.query, keep_blank_values=True)
            )
        ):
            raise Problem("invalid_resolver")
    except (TypeError, ValueError, AttributeError):
        raise Problem("invalid_resolver") from None
    # Some Zotero profiles still contain the previous Tsinghua Primo host.
    # Translate only this known endpoint here, without editing the Zotero profile.
    if base == TSINGHUA.replace(".com.cn/", ".com/"):
        return TSINGHUA
    return base


def lookup(settings, doi, reason=None):
    base = resolver(settings)
    params = {
        "url_ver": "Z39.88-2004",
        "rfr_id": "info:sid/papercrow",
        "rft_val_fmt": "info:ofi/fmt:kev:mtx:journal",
        "rft.genre": "article",
        "rft_id": "info:doi/" + doi,
    }
    link = base + ("&" if "?" in base else "?") + urlencode(params)
    result = dict(status="library_lookup", doi=doi, part="main", openurl=link)
    if reason:
        result["previous"] = reason
    if base == TSINGHUA:
        result["databases"] = NAV
        # Only publishers actually verified in the university database directory.
        if doi.startswith("10.1021/"):
            result["gateway"] = TLINK + quote(doi, safe="/")
    return result


DOMAINS = (
    "doi.org",
    "acs.org",
    "springer.com",
    "nature.com",
    "wiley.com",
    "sciencedirect.com",
    "elsevier.com",
    "rsc.org",
    "iop.org",
    "cell.com",
    "science.org",
    "aps.org",
    "aip.org",
    "tandfonline.com",
    "sagepub.com",
    "scitation.org",
    "oup.com",
    "ieee.org",
    "mdpi.com",
)
ACTIVE = {
    "starting",
    "resolving",
    "publisher_lookup",
    "following_resolver",
    "fetching_pdf",
    "login_required",
}
TERMINAL = {
    "login_cancelled",
    "login_timeout",
    "library_timeout",
    "no_library_pdf",
    "download_failed",
    "library_navigation_failed",
    "doi_mismatch",
    "publisher_not_configured",
    "unsafe_download",
    "webview_unavailable",
}


def spool(root, doi):
    return root / "library-jobs" / hashlib.sha256(doi.encode()).hexdigest()


def state_at(folder):
    try:
        state = (folder / "state").read_text(encoding="utf8").strip()
        if state in ACTIVE and time.time() - (folder / "state").stat().st_mtime > 400:
            return "library_timeout"
        if state in ACTIVE | TERMINAL | {"received"}:
            return state
        return "download_failed"
    except FileNotFoundError:
        return None


def run_browser(settings, doi, folder):
    exe = Path(settings.get("browser_worker", ""))
    if not exe.is_absolute() or not exe.is_file():
        raise Problem("library_worker_not_configured")
    steps = lookup(settings, doi)
    allowed = set(DOMAINS)
    allowed.add(urlsplit(steps["openurl"]).hostname)
    if "databases" in steps:
        allowed.update(("tsinghua.edu.cn", "exlibrisgroup.com.cn"))
    for host in settings.get("library_hosts", []):
        if not re.fullmatch(r"[a-z0-9-]+(?:[.][a-z0-9-]+)+", host):
            raise Problem("invalid_library_hosts")
        allowed.add(host)
    profile = folder.parent / "webview"
    profile.mkdir(exist_ok=True)
    fallback = steps.get("gateway", "https://doi.org/" + quote(doi, safe="/"))
    env = {
        k: v
        for k, v in os.environ.items()
        if k.upper()
        in (
            "SYSTEMROOT",
            "SYSTEMDRIVE",
            "WINDIR",
            "USERPROFILE",
            "APPDATA",
            "LOCALAPPDATA",
            "TEMP",
            "TMP",
            "PATH",
            "PROGRAMFILES",
            "PROGRAMFILES(X86)",
        )
    }
    (folder / "state").write_text("starting", encoding="utf8")
    try:
        return subprocess.Popen(
            [str(exe), doi, str(profile), steps["openurl"], fallback, ",".join(sorted(allowed))],
            cwd=folder,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except OSError:
        (folder / "state").write_text("webview_unavailable")
        raise Problem("webview_unavailable") from None


def obtain(settings, root, doi, work, retry=False):
    """A browser may outlive the MCP call during authentication. Rejoin by DOI."""
    folder = spool(root, doi)
    folder.mkdir(exist_ok=True, parents=True)
    state = state_at(folder)
    if state in TERMINAL and not retry:
        raise Problem(state)
    process = None
    if state is None or (retry and state not in ACTIVE):
        for filename in ("state", "article.tmp", "download.tmp", "article.pdf"):
            (folder / filename).unlink(missing_ok=True)
        process = run_browser(settings, doi, folder)
    end = time.monotonic() + 42
    while True:
        state = state_at(folder)
        if state == "received":
            pdf = folder / "article.pdf"
            if pdf.is_symlink() or not pdf.is_file() or pdf.stat().st_size > MAX:
                raise Problem("unsafe_download")
            dest = work / "article.pdf"
            shutil.copyfile(pdf, dest)
            return dest
        if state == "login_required" or state in TERMINAL:
            raise Problem(state)
        if process and process.poll() is not None:
            if state_at(folder) == "received":
                continue
            raise Problem("library_worker_stopped")
        if time.monotonic() > end:
            raise Problem("library_pending")
        time.sleep(0.25)


def finish(root, doi):
    folder = spool(root, doi)
    if state_at(folder) == "received":
        for filename in ("article.pdf", "article.tmp", "state"):
            (folder / filename).unlink(missing_ok=True)


def copy_download(settings, download_id, dest):
    """Copy only a bounded completed download from the configured T3 storage root."""
    root = Path(settings.get("t3_downloads", ""))
    if not root.is_absolute() or not DOWNLOAD.fullmatch(download_id):
        raise Problem("invalid_download_id")
    try:
        path = (root / download_id).resolve(strict=True)
        if not path.is_relative_to(root.resolve()) or not path.is_file() or path.stat().st_size > MAX:
            raise Problem("browser_download_missing")
        shutil.copyfile(path, dest)
    except OSError:
        raise Problem("browser_download_missing") from None
