"""Opt-in ingestion worker, separate from the read-only MCP server."""

import argparse
import asyncio
import os
import tomllib
from pathlib import Path

import httpx

from .nest import Nest
from .reader import compact
from .server import configure
from .source import Problem


async def poll(
    desk, library, parents, collection=None, interval=0, refresh=False, emit=print, attachments=None
):
    if not isinstance(desk.source, Nest) or bool(parents) == bool(collection):
        raise Problem("configure_nest_and_scope")
    if attachments and (not parents or len(parents) != 1):
        raise Problem("one_paper_required")
    if collection and not hasattr(desk.source.source, "parents"):
        raise Problem("collection_unavailable")
    if interval < 0 or (refresh and interval):
        raise Problem("invalid_interval")
    while True:
        ok = True
        try:
            targets = parents or desk.source.source.parents(library, collection)
            for parent in dict.fromkeys(targets):
                try:
                    status = await desk.source.sync(library, parent, desk.reader, attachments, refresh)
                except Problem as e:
                    status = dict(parent=parent, state="failed", error=str(e))
                if status["state"] != "ready":
                    ok = False
                emit(compact(status), flush=True)
        except (httpx.HTTPError, Problem, OSError, ValueError):
            emit(compact(dict(state="failed", error="source_unavailable")), flush=True)
            ok = False
        if not interval:
            return ok
        await asyncio.sleep(interval)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--library", default="users/0")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--parent", action="append")
    group.add_argument("--collection")
    parser.add_argument("--attachment", action="append")
    parser.add_argument("--watch", type=int, default=0, help="Repeat every N seconds, Ctrl+C to stop")
    parser.add_argument("--refresh", action="store_true", help="Regenerate selected cards once")
    args = parser.parse_args()
    try:
        config = tomllib.loads(Path(os.environ["PAPERCROW_CONFIG"]).read_text("utf-8-sig"))
        ok = asyncio.run(
            poll(
                configure(config),
                args.library,
                args.parent,
                args.collection,
                args.watch,
                args.refresh,
                attachments=args.attachment,
            )
        )
        if not ok:
            raise SystemExit(1)
    except KeyboardInterrupt:
        pass
    except (OSError, KeyError, TypeError, ValueError, Problem):
        raise SystemExit("Check PAPERCROW_CONFIG, scope and sync settings.") from None


if __name__ == "__main__":
    main()
