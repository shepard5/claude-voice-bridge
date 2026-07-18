#!/usr/bin/env python3
"""End-to-end test for the voice bridge MCP surface.

Usage:
    python test_client.py <mcp-url> [--smoke]

--smoke: initialize + list tools + list_projects only (no Claude Code run).
Full mode: starts a haiku task in the playground project, polls to completion,
verifies the file it was asked to create, then tests claude_reply (resume) by
asking it to delete the file again.
"""

import asyncio
import json
import sys
import time
from pathlib import Path

from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client

PLAYGROUND = Path(__file__).resolve().parent / "playground"
TARGET = PLAYGROUND / "hello_voice.txt"
EXPECTED = "hello from the voice bridge"


def payload(result) -> dict:
    sc = getattr(result, "structuredContent", None)
    if isinstance(sc, dict):
        if set(sc) == {"result"}:
            return sc["result"]
        return sc
    for c in result.content or []:
        text = getattr(c, "text", None)
        if text:
            try:
                return json.loads(text)
            except ValueError:
                return {"say": text}
    return {}


async def poll(session, task_id, timeout=300):
    start = time.time()
    last = ""
    while time.time() - start < timeout:
        st = payload(await session.call_tool("claude_status", {"task_id": task_id}))
        line = f"[{int(time.time() - start):3d}s] {st.get('state')}: {st.get('say', '')[:110]}"
        if line[7:] != last:
            print(line)
            last = line[7:]
        if st.get("state") in ("done", "failed", "stopped"):
            return st
        await asyncio.sleep(5)
    raise SystemExit("TIMEOUT waiting for task")


async def main():
    url = sys.argv[1]
    smoke = "--smoke" in sys.argv
    async with streamablehttp_client(url) as (read, write, _):
        async with ClientSession(read, write) as session:
            await session.initialize()
            tools = await session.list_tools()
            names = [t.name for t in tools.tools]
            print("TOOLS:", names)
            assert {"list_projects", "claude_code", "claude_status",
                    "claude_result", "claude_reply", "claude_stop"} <= set(names)

            projects = payload(await session.call_tool("list_projects", {}))
            print("PROJECTS:", projects.get("say"))
            assert "playground" in (projects.get("projects") or [])
            if smoke:
                print("SMOKE OK")
                return

            TARGET.unlink(missing_ok=True)

            r = payload(await session.call_tool("claude_code", {
                "request": "Create a file named hello_voice.txt containing exactly "
                           f"this single line: {EXPECTED}",
                "project": "playground",
                "model": "haiku",
                "background": True,
            }))
            print("START:", r.get("say"))
            tid = r["task_id"]

            st = await poll(session, tid)
            assert st["state"] == "done", f"task ended {st['state']}: {st.get('say')}"
            res = payload(await session.call_tool("claude_result", {"task_id": tid}))
            print("RESULT say:", res.get("say"))
            print("RESULT cost:", res.get("cost_usd"))
            content = TARGET.read_text().strip()
            assert content == EXPECTED, f"file content mismatch: {content!r}"
            print("PASS 1: file created correctly")

            r2 = payload(await session.call_tool("claude_reply", {
                "task_id": tid,
                "message": "Now delete hello_voice.txt.",
            }))
            print("REPLY:", r2.get("say"))
            if r2.get("state") != "done":
                st2 = await poll(session, tid)
                assert st2["state"] == "done", f"reply ended {st2['state']}: {st2.get('say')}"
            assert not TARGET.exists(), "hello_voice.txt still exists after delete request"
            print("PASS 2: resume/follow-up worked (file deleted)")
            print("ALL TESTS PASSED")


if __name__ == "__main__":
    asyncio.run(main())
