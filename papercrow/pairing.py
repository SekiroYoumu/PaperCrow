"""Client registrations belong to Zotero. Config contains only a credential reference."""

import json
import os
import re
import secrets
import time
from pathlib import Path

from .source import Problem

ID = re.compile("[a-f0-9]{32}")
CUSTOM = "other"


def save_json(path, value):
    temp = path.with_name(path.name + "." + secrets.token_hex(6))
    temp.write_text(json.dumps(value, ensure_ascii=False), encoding="utf8")
    try:
        for attempt in range(7):
            try:
                os.replace(temp, path)
                return
            except PermissionError:
                if attempt == 6:
                    raise
                time.sleep(0.015 * (attempt + 1))
    finally:
        temp.unlink(missing_ok=True)


def secret(uid, action="read"):
    import win32cred as cred

    if not ID.fullmatch(uid):
        raise Problem("invalid_grant")
    name = "PaperCrow/Pair/" + uid
    if action == "delete":
        cred.CredDelete(name, cred.CRED_TYPE_GENERIC, 0)
    elif action == "new":
        cred.CredWrite(
            dict(
                Type=cred.CRED_TYPE_GENERIC,
                TargetName=name,
                UserName="PaperCrow",
                CredentialBlob=secrets.token_hex(32),
                Persist=cred.CRED_PERSIST_LOCAL_MACHINE,
            ),
            0,
        )
        try:
            if not secret(uid):
                raise Problem("credential_not_saved")
        except Exception:
            secret(uid, "delete")
            raise
    else:
        blob = cred.CredRead(name, cred.CRED_TYPE_GENERIC, 0)["CredentialBlob"]
        return blob.encode("utf-16-le") if isinstance(blob, str) else blob


def pipe_name(root):
    import hashlib

    return (
        "\\\\.\\pipe\\PaperCrow-"
        + hashlib.sha256(str(root.resolve()).casefold().encode()).hexdigest()[:32]
    )


def paths():
    home = Path.home()
    return {
        "Codex": Path(os.environ.get("CODEX_HOME", home / ".codex")) / "config.toml",
        "Claude Desktop": Path(os.environ["APPDATA"]) / "Claude" / "claude_desktop_config.json",
        "Claude Code": Path(os.environ.get("CLAUDE_CONFIG_DIR", home)) / ".claude.json",
        "VS Code": Path(os.environ["APPDATA"]) / "Code" / "User" / "mcp.json",
    }


def stdio_entry(root, uid):
    if not ID.fullmatch(uid):
        raise Problem("invalid_grant")
    return dict(
        command=str(root / "app" / "python.exe"), args=["-I", "-m", "papercrow.bridge", str(root), uid]
    )


def registration(root, grant, remove=False):
    """Preserve unrelated registrations. Never replace an unknown existing service."""
    client = grant["client"]
    uid = grant["id"]
    entry = stdio_entry(root, uid)
    if grant.get("manual"):
        # Keep paths and the grant identifier out of the chat prompt. The short
        # file name locates a configuration, not a bearer credential.
        code = grant["code"]
        if not re.fullmatch("[a-f0-9]{16}", code):
            raise Problem("invalid_grant")
        target = root / "connections" / f"pc-{code}.json"
        if remove:
            target.unlink(missing_ok=True)
            return
        target.parent.mkdir(exist_ok=True)
        save_json(target, {"mcpServers": {"papercrow": entry}})
        return

    import tomlkit

    path = paths()[client]
    path.parent.mkdir(exist_ok=True, parents=True)
    original = path.read_bytes() if path.exists() else b""
    raw = original.decode("utf-8-sig")
    toml = client == "Codex"
    config = tomlkit.parse(raw) if toml else json.loads(raw or "{}")
    field = "mcp_servers" if toml else "servers" if client == "VS Code" else "mcpServers"
    services = config.setdefault(field, {})
    # Keep command stable across updates. A different registration must never inherit this grant.
    name = "papercrow"
    if client in ("Claude Code", "VS Code"):
        entry["type"] = "stdio"
    if remove:
        if name not in services or list(services[name].get("args", ())) != entry["args"]:
            return
        del services[name]
    elif (
        name in services
        and grant.get("switch_legacy")
        and "papercrow.server" in services[name].get("args", [])
    ):
        services[name] = entry
    elif name in services:
        raise Problem("existing_registration")
    else:
        services[name] = entry
    text = tomlkit.dumps(config) if toml else json.dumps(config, ensure_ascii=False, indent=2)
    if toml:
        import tomllib

        parsed = tomllib.loads(text)
        if not remove and parsed[field][name]["args"] != entry["args"]:
            raise Problem("invalid_registration")
    if original:
        backup = root / "backups"
        backup.mkdir(exist_ok=True)
        (backup / (uid + ("-remove" if remove else "-before"))).write_bytes(original)
    tmp = path.with_name(path.name + "." + uid + ".tmp")
    tmp.write_text(text, encoding="utf8")
    if (path.read_bytes() if path.exists() else b"") != original:
        tmp.unlink()
        raise Problem("config_in_use")
    os.replace(tmp, path)
    # An acknowledgement means we actually read this registration back from disk.
    text = path.read_text(encoding="utf-8-sig")
    parsed = tomlkit.parse(text) if toml else json.loads(text)
    if parsed.get(field, {}).get(name) != (None if remove else entry):
        raise Problem("config_in_use")
