#!/usr/bin/env python3
"""Stand-in for the claude CLI used by test_client.py when real credentials
are unavailable. Speaks the same stream-json protocol the bridge parses and
actually performs the two playground operations the test asks for."""

import json
import os
import sys
import time

args = sys.argv[1:]


def flag(name, default=None):
    return args[args.index(name) + 1] if name in args else default


prompt = flag("-p", "")
resume = flag("--resume")
model = flag("--model", "?")
session_id = resume or "fake-session-0001"


def emit(obj):
    print(json.dumps(obj), flush=True)
    time.sleep(1.5)


emit({"type": "system", "subtype": "init", "session_id": session_id, "model": model})

target = os.path.join(os.getcwd(), "hello_voice.txt")
low = prompt.lower()
if "delete" in low:
    emit({"type": "assistant", "message": {"content": [
        {"type": "text", "text": "Deleting the file now."},
        {"type": "tool_use", "name": "Bash", "input": {"command": "rm hello_voice.txt"}},
    ]}})
    if os.path.exists(target):
        os.remove(target)
    final = ("Removed hello_voice.txt as requested.\n\n"
             "SPOKEN: Done — I deleted the hello file from the playground.")
else:
    emit({"type": "assistant", "message": {"content": [
        {"type": "text", "text": "Creating hello_voice.txt."},
        {"type": "tool_use", "name": "Write", "input": {"file_path": target}},
    ]}})
    with open(target, "w") as f:
        f.write("hello from the voice bridge\n")
    final = ("Created hello_voice.txt with the requested content.\n\n"
             "SPOKEN: All set — I created the hello file in the playground with "
             "the exact line you asked for.")

emit({"type": "result", "subtype": "success", "is_error": False,
      "result": final, "session_id": session_id, "total_cost_usd": 0.0012,
      "num_turns": 2})
