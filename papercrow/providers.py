"""Public model settings. Keys for compatible endpoints are scoped to their full API root."""

import hashlib
import re
from urllib.parse import urlsplit

DEEPSEEK = dict(base_url="https://api.deepseek.com", model="deepseek-flash")


def loopback(base):
    return urlsplit(base).hostname in ("localhost", "127.0.0.1", "::1")


def api_root(value):
    if not isinstance(value, str) or not 1 <= len(value) <= 512 or re.search(r"[\s\\?#@]", value):
        raise ValueError("invalid endpoint")
    url = urlsplit(value)
    if (
        not url.hostname
        or not re.fullmatch(
            r"[\w.-]+|\[::1\]", url.netloc.rsplit(":", 1)[0] if url.port else url.netloc, re.ASCII
        )
        or url.port == 0
        or not re.fullmatch(r"[/a-zA-Z0-9._~-]*", url.path)
        or any(p in (".", "..") for p in url.path.split("/"))
        or (url.scheme != "https" and not (url.scheme == "http" and loopback(value)))
    ):
        raise ValueError("invalid endpoint")
    path = url.path.rstrip("/").removesuffix("/chat/completions").rstrip("/")
    return f"{url.scheme}://{url.netloc.lower()}{path}"


def compatible_target(base, model):
    if (
        not isinstance(model, str)
        or not 1 <= len(model) <= 200
        or not model.isprintable()
        or model != model.strip()
    ):
        raise ValueError("invalid model")
    return dict(base_url=api_root(base), model=model, custom=True)


def service(target):
    if target == DEEPSEEK:
        return "deepseek"
    return "compatible-" + hashlib.sha256(api_root(target["base_url"]).encode()).hexdigest()
