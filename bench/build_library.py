"""Build PaperCrow's private, Windows WebView2 library client. Run once after updating its source."""

import hashlib
import io
import os
import subprocess
import zipfile
from pathlib import Path

import httpx

VERSION = "1.0.2903.40"
SHA256 = "ef128016dd1e51c59178c827ed5b8aa3322c57afa8675d930f8109505542ad74"
BASE = Path(__file__).resolve().parents[1]
DEST = BASE / ".local" / "library-client"


def main():
    DEST.mkdir(exist_ok=True, parents=True)
    sdk = DEST / "sdk.nupkg"
    if not sdk.exists():
        url = "https://api.nuget.org/v3-flatcontainer/microsoft.web.webview2/" + VERSION
        r = httpx.get(
            url + "/microsoft.web.webview2." + VERSION + ".nupkg",
            timeout=60,
            follow_redirects=True,
            trust_env=False,
        )
        r.raise_for_status()
        data = r.content
    else:
        data = sdk.read_bytes()
    if hashlib.sha256(data).hexdigest() != SHA256:
        raise SystemExit("Check WebView2 SDK package")
    if not sdk.exists():
        sdk.write_bytes(data)
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        for path in [
            "lib/net462/Microsoft.Web.WebView2.Core.dll",
            "lib/net462/Microsoft.Web.WebView2.WinForms.dll",
            "runtimes/win-x64/native/WebView2Loader.dll",
        ]:
            target = DEST / Path(path).name
            if not target.exists() or target.read_bytes() != z.read(path):
                target.write_bytes(z.read(path))
    csc = Path(os.environ["WINDIR"]) / "Microsoft.NET/Framework64/v4.0.30319/csc.exe"
    subprocess.run(
        [
            str(csc),
            "/nologo",
            "/target:winexe",
            "/platform:x64",
            "/optimize+",
            "/out:PaperCrowLibrary.exe",
            "/r:System.Windows.Forms.dll",
            "/r:System.Drawing.dll",
            "/r:System.Web.Extensions.dll",
            "/r:Microsoft.Web.WebView2.Core.dll",
            "/r:Microsoft.Web.WebView2.WinForms.dll",
            str(BASE / "papercrow" / "WebReader.cs"),
        ],
        check=True,
        cwd=DEST,
    )


if __name__ == "__main__":
    main()
