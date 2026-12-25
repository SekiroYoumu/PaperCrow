"""An actual SDK client. Only bundled fiction is reachable in this benchmark."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from .evidence import Document
from .reader import compact
from .source import QUESTION, Fixtures

CASES = ("NEGATIVE", "POSITIVE", "NOSI0001", "TRANS001")


@asynccontextmanager
async def client(chat=False):
    # The client cannot inherit a user's real library configuration by accident.
    with TemporaryDirectory() as tmp:
        path = Path(tmp) / "flight.toml"
        config = 'source="fixtures"\n'
        env = {"PAPERCROW_CONFIG": str(path), "PYTHONUTF8": "1"}
        if chat:
            base = os.environ["PAPERCROW_BASE_URL"].strip().rstrip("/").removesuffix("/chat/completions")
            config += (
                '[reader]\nmode="chat"\ntimeout=120\nbase_url='
                + json.dumps(base)
                + "\nmodel="
                + json.dumps(os.environ["PAPERCROW_MODEL"])
            )
            env["PAPERCROW_API_KEY"] = os.getenv("PAPERCROW_API_KEY", "")
        path.write_text(config, encoding="utf-8")
        params = StdioServerParameters(command=sys.executable, args=["-m", "papercrow.server"], env=env)
        async with stdio_client(params) as streams, ClientSession(*streams) as session:
            await session.initialize()
            yield session


async def invoke(session, records, name, **args):
    value = await session.call_tool(name, args)
    assert not value.isError and len(value.content) == 1
    output = value.model_dump_json(by_alias=True, exclude_none=True)
    records.append(dict(tool=name, arguments=args, output=output))
    return json.loads(value.content[0].text)


def size(records):
    return sum(len(r["output"]) for r in records)


async def compare(session, parent):
    direct, delegated, checks = [], [], []
    info = await invoke(session, delegated, "inspect", parent=parent)
    keys = info["suggested_scope"]
    note = await invoke(session, delegated, "ask", parent=parent, attachments=keys, question=QUESTION)
    lead = note.get("lead")
    refs = list(dict.fromkeys(e for f in note.get("findings", []) for e in f["evidence_ids"]))
    followup = lead["evidence_ids"][0] if lead else None
    si = next((a["key"] for a in info["attachments"] if a["role"] == "supplement"), None)
    if followup or (not si and refs):
        followup = followup or refs[0]
        retrieved = await invoke(session, delegated, "read", evidence_id=followup)
    else:
        retrieved = {}
    if si and retrieved.get("label") != "Table S2":
        # A reader can miss the lead. Count the explicit lookup, too.
        await invoke(session, delegated, "read", parent=parent, attachment=si, at="Table S2")
    for eid in dict.fromkeys(refs + (lead["evidence_ids"] if lead else [])):
        if eid != followup:
            await invoke(session, checks, "read", evidence_id=eid)

    # Give the direct reader the same scope, no model, and no redundant table request.
    await invoke(session, direct, "inspect", parent=parent)
    original = []
    for key in keys:
        outline = await invoke(session, direct, "inspect", parent=parent, attachment=key)
        count = outline["blocks"]
        for start in range(1, count + 1, 5):
            result = await invoke(
                session,
                direct,
                "read",
                parent=parent,
                attachment=key,
                at=f"b{min(start + 2, count)}",
                context=2,
            )
            original.append(result["text"])
            original.extend(row["text"] for row in result["nearby"])
    items = [i for i in Fixtures().items[parent] if i.key in keys]
    raw = [i.text for i in items]
    expected = [b.text for item in items for b in Document("users/0", parent, item).blocks]
    assert sorted(expected) == sorted(original)
    return dict(
        parent=parent,
        direct=direct,
        delegated=delegated,
        extra_checks=checks,
        counts=dict(
            direct=size(direct),
            delegated=size(delegated),
            with_checks=size(delegated) + size(checks),
            raw_md=sum(map(len, raw)),
        ),
    )


async def run(chat, cases, output):
    async with client(chat) as session:
        results = []
        for parent in cases:
            trial = await compare(session, parent)
            results.append(trial)
            note = json.loads(json.loads(trial["delegated"][1]["output"])["content"][0]["text"])
            print(parent, compact(trial["counts"]), compact(note), flush=True)
            if output:
                output.parent.mkdir(parents=True, exist_ok=True)
                output.write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--chat",
        action="store_true",
        help="use PAPERCROW_BASE_URL, PAPERCROW_MODEL and PAPERCROW_API_KEY",
    )
    parser.add_argument("--case", action="append", choices=CASES)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    if args.chat:
        os.environ.setdefault("PAPERCROW_BASE_URL", "https://api.deepseek.com")
        os.environ.setdefault("PAPERCROW_MODEL", "deepseek-flash")
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    asyncio.run(run(args.chat, args.case or CASES, args.output))


if __name__ == "__main__":
    main()
