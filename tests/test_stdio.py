import asyncio
import json

from papercrow.flight import client, compare, invoke


def test_real_stdio_restart():
    async def verify():
        async with client() as session:
            assert {t.name for t in (await session.list_tools()).tools} == {
                "inspect",
                "ask",
                "read",
                "locate",
                "gallery",
                "figure",
            }
            trial = await compare(session, "POSITIVE")
            table = json.loads(json.loads(trial["delegated"][-1]["output"])["content"][0]["text"])
            assert "350" in table["text"] and table["label"] == "Table S2"
        async with client() as restarted:
            assert await invoke(restarted, [], "read", evidence_id=table["evidence_id"]) == table
            err = await invoke(restarted, [], "read", parent="NEGATIVE", attachment="SUPP0002", at="s1")
            assert err["error"] == "attachment_not_in_item"

    asyncio.run(verify())
