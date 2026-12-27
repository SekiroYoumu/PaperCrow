"""Windows Credential Manager for the current user. Never enumerate unrelated credentials."""

import json
import os
import re

from .providers import compatible_target, loopback
from .providers import service as credential_id

TARGETS = {"deepseek": "PaperCrow/DeepSeek", "mineru": "PaperCrow/MinerU"}


def target_name(service):
    if re.fullmatch("compatible-[0-9a-f]{64}", service):
        return "PaperCrow/Compatible/" + service.removeprefix("compatible-")
    return TARGETS[service]


def stored(service, *, strict=False):
    if os.name != "nt":
        return ""
    import pywintypes
    import win32cred

    try:
        entry = win32cred.CredRead(target_name(service), win32cred.CRED_TYPE_GENERIC, 0)
        value = entry["CredentialBlob"]
        return value if isinstance(value, str) else value.decode("utf-16-le")
    except pywintypes.error as exc:
        if strict and exc.winerror != 1168:  # ERROR_NOT_FOUND means not set yet.
            raise
        return ""
    except UnicodeError:
        if strict:
            raise
        return ""


def save(service, value):
    import win32cred

    if not value.strip():
        raise ValueError("empty credential")
    win32cred.CredWrite(
        dict(
            Type=win32cred.CRED_TYPE_GENERIC,
            TargetName=target_name(service),
            UserName="PaperCrow",
            CredentialBlob=value,
            Persist=win32cred.CRED_PERSIST_LOCAL_MACHINE,
        ),
        0,
    )
    if stored(service) != value:
        raise RuntimeError("credential verification failed")


def chat_key(base):
    from urllib.parse import urlsplit

    explicit = os.getenv("PAPERCROW_API_KEY")
    if explicit:
        return explicit
    url = urlsplit(base)
    if url.scheme == "https" and url.netloc == "api.deepseek.com":
        return stored("deepseek")
    return ""


def mineru_key():
    return os.getenv("PAPERCROW_MINERU_KEY") or stored("mineru")


def key_input(service, stream):
    """The settings form uses an anonymous stdin pipe, never the command queue."""
    if service not in TARGETS:
        raise ValueError("unknown service")
    value = stream.read(1025)
    if not 1 <= len(value) <= 1024 or any(c < 33 or c > 126 for c in value):
        raise ValueError("invalid key format")
    save(service, value.decode("ascii"))


def probe_service(service, stream, *, transport=None):
    """User-triggered read-only check. No paper, upload slot, inference or key write."""
    import uuid

    import httpx

    if service not in TARGETS:
        raise ValueError("unknown service")
    key = stream.read(1025).decode("ascii") or stored(service, strict=True)
    if not key:
        return 5
    if not re.fullmatch(r"[!-~]{1,1024}", key):
        return 4
    # MinerU has no documented token-only endpoint. Query a fresh, unassigned
    # task ID. A task-not-found response confirms reachability, not parse quota.
    url = (
        "https://api.deepseek.com/models"
        if service == "deepseek"
        else f"https://mineru.net/api/v4/extract/task/{uuid.uuid4()}"
    )
    try:
        with httpx.Client(transport=transport, trust_env=False, timeout=10, follow_redirects=False) as c:
            response = c.get(url, headers={"Authorization": "Bearer " + key})
        if response.status_code in (401, 403):
            return 6
        if response.status_code == 429:
            return 7
        if not response.is_success and not (service == "mineru" and response.status_code == 404):
            return 10
        data = response.json()
        if not isinstance(data, dict):
            return 10
        if service == "deepseek":
            return 0 if data.get("object") == "list" and isinstance(data.get("data"), list) else 10
        code = str(data.get("code"))
        if code in ("A0202", "A0211"):
            return 6
        return 0 if code == "-60012" else 10
    except httpx.TimeoutException:
        return 8
    except (httpx.HTTPError, ValueError):
        return 10


def compatible_input(action, stream):
    """Receive only through stdin. Return fixed status codes, never provider responses."""
    request = json.loads(stream.read(8193))
    target = compatible_target(request["base_url"], request["model"])
    name = credential_id(target)
    if action == "compatible-probe":
        return 16 + int(bool(stored(name, strict=True)))
    key = request.get("key", "")
    if key and not re.fullmatch(r"[!-~]{1,1024}", key):
        raise ValueError("invalid key")
    if action == "compatible-save":
        save(name, key)
        return 0
    if action != "compatible-test":
        raise ValueError("unknown action")
    import asyncio

    from .model import ChatReader
    from .source import Problem

    key = key or stored(name, strict=True)
    if not key and not loopback(target["base_url"]):
        return 5
    reader = ChatReader(target["base_url"], target["model"], key)
    try:
        answer, _ = asyncio.run(
            asyncio.wait_for(
                reader.complete(
                    [{"role": "user", "content": 'Return only this JSON object: {"ok":true}'}]
                ),
                30,
            )
        )
        return 0 if json.loads(answer) == {"ok": True} else 9
    except ValueError:
        return 9
    except TimeoutError:
        return 8
    except Problem as exc:
        return {"model_unauthorized": 6, "model_rate_limited": 7}.get(str(exc), 10)


if __name__ == "__main__":
    import sys

    try:
        action = sys.argv[1]
        if action.startswith("compatible-"):
            sys.exit(compatible_input(action, sys.stdin.buffer))
        if action in ("deepseek-test", "mineru-test"):
            sys.exit(probe_service(action.removesuffix("-test"), sys.stdin.buffer))
        if action == "probe":
            # A GUI parent does not necessarily have working stdin/stdout handles.
            # 16..19 distinguish valid answers (two presence flags) from launch failures.
            sys.exit(
                16 + int(bool(stored("deepseek", strict=True))) + 2 * bool(stored("mineru", strict=True))
            )
        if action == "status":
            print(json.dumps({service: bool(stored(service)) for service in TARGETS}))
        else:
            key_input(action, sys.stdin.buffer)
    except ValueError:
        sys.exit(4)
    except Exception:
        # No exceptions or values from the input pipe may reach a console or log.
        sys.exit(1)
