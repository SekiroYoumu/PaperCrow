"""Opt-in local figure handoff for chat clients. No scripts or network resources."""

import base64
import hashlib
from html import escape
from os import replace
from tempfile import NamedTemporaryFile


def cache(root, data, suffix):
    path = root / (hashlib.sha256(data).hexdigest() + suffix)
    if not path.is_file() or path.read_bytes() != data:
        with NamedTemporaryFile(dir=root, delete=False) as f:
            f.write(data)
        replace(f.name, path)
    return path.as_posix()


def prepare(nest, meta, images):
    root = nest.root / "display"
    root.mkdir(exist_ok=True)
    paths = [
        cache(root, base64.b64decode(i.data), ".png" if i.mimeType == "image/png" else ".jpg")
        for i in images
    ]
    origin = meta.get("filename", f"PDF · p. {meta['page']}" if "page" in meta else "")
    if meta["view"] == "region":
        origin += " · 局部放大"
    pictures = "".join(
        '<img alt="' + escape(meta.get("at") or "Figure") + '" src="' + escape(p) + '">' for p in paths
    )
    html = f"""<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<style>
body,figure{{margin:0}}img{{display:block;width:100%;height:auto;object-fit:contain;max-height:74rem}}
figcaption{{margin:10px 0 0;line-height:1.55;font-size:14px;overflow-wrap:anywhere}}
small{{display:block;margin-top:7px;color:var(--muted-foreground);overflow-wrap:anywhere}}
</style></head><body><figure>{pictures}
<figcaption>{escape(meta.get("caption", ""))}</figcaption>
<small>{escape(origin)}</small></figure></body></html>"""
    return dict(html=cache(root, html.encode(), ".html"), images=paths)
