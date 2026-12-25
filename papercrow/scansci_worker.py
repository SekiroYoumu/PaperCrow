"""Run with the isolated ScanSci interpreter. Accept only a validated public identifier."""

import contextlib
import importlib.metadata
import json
import os
import sys
from pathlib import Path


def main():
    os.environ["SCANSCI_PDF_PROFILE"] = "qoder"
    from scansci_pdf import config, sources

    options = config.load_config()
    if (
        importlib.metadata.version("scansci-pdf") != "1.21.0"
        or not config.is_legal_only_profile()
        or options.get("scihub_enabled") is not False
        or options.get("download_strategy") != "legal_only"
    ):
        return "compliance_unverified"
    identifier = sys.argv[1]
    institution = sys.argv[2] == "institution"
    result = sources.download(
        identifier,
        Path.cwd(),
        strategy="legal_only",
        scihub_enabled=False,
        _institutional=institution,
        rename=False,
    )
    if list(Path.cwd().glob("*.pdf")):
        return "received"
    status = str(result).lower()
    for code, terms in {
        "rate_limited": ["429", "rate limit"],
        "login_required": ["login required", "sign in", "401"],
        "access_denied": ["403", "forbidden", "access denied"],
    }.items():
        if any(x in status for x in terms):
            return code
    return "no_authorized_copy"


if __name__ == "__main__":
    try:
        with contextlib.redirect_stdout(sys.stderr):
            state = main()
    except Exception:
        state = "provider_unavailable"
    print(json.dumps({"state": state}))
