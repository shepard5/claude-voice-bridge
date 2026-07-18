#!/usr/bin/env python3
"""claude-voice-bridge — drive Claude Code on this Mac by voice.

One small server, two consumers:

  * OpenAI Realtime API (the voice path): static/voice.html opens a WebRTC
    voice session with gpt-realtime; the session is configured server-side
    (via /rt-secret) with this bridge attached as a remote MCP server, so the
    voice agent can start, steer, and report on headless Claude Code runs.
  * ChatGPT developer-mode connector (text chats only — ChatGPT's voice mode
    cannot call connectors as of July 2026): add the same /mcp URL as a
    custom connector.

External surface (exposed publicly via `tailscale funnel`), gated by a secret
path token from config.json:

  /<token>/health      liveness probe
  /<token>/voice       the voice client page
  /<token>/rt-secret   POST -> mints an ephemeral OpenAI Realtime client secret
  /<token>/mcp         MCP endpoint (streamable HTTP, stateless JSON)

Claude Code runs as `claude -p <task> --output-format stream-json` in an
allow-listed project directory; a reader thread folds the event stream into a
voice-friendly status. Tools return a short `say` string written for speech
plus structured detail — never raw code or diffs.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import signal
import subprocess
import threading
import time
from collections import OrderedDict, deque
from pathlib import Path

import httpx
import uvicorn
from starlette.responses import FileResponse, JSONResponse

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations

try:
    from mcp.server.transport_security import TransportSecuritySettings

    # The funnel fronts us with a public hostname; the path token is the gate.
    _TRANSPORT_SECURITY = TransportSecuritySettings(enable_dns_rebinding_protection=False)
except Exception:
    _TRANSPORT_SECURITY = None

ROOT = Path(__file__).resolve().parent
CONFIG_PATH = ROOT / "config.json"
if not CONFIG_PATH.exists():
    raise SystemExit("config.json missing — see README.md")
CFG = json.loads(CONFIG_PATH.read_text())
TOKEN = CFG["token"]
TASKS_DIR = ROOT / "tasks"
TASKS_DIR.mkdir(exist_ok=True)

CLAUDE_BIN = (
    CFG.get("claude_bin")
    or shutil.which("claude")
    or str(Path.home() / ".claude" / "local" / "claude")
)

VOICE_SUFFIX = (
    "\n\nNote: you were started from a voice interface. End your final reply "
    "with a line starting exactly 'SPOKEN: ' followed by a 2-3 sentence "
    "plain-language summary of what you did, written to be read aloud "
    "(no code, no file paths unless essential)."
)

VALID_MODELS = {"sonnet", "opus", "haiku", "fable"}
MODEL_ALIASES = {"fable": "claude-fable-5"}
VALID_EFFORT = {"low", "medium", "high"}
EDIT_TOOLS = {"Edit", "Write", "MultiEdit", "NotebookEdit"}

LOCK = threading.Lock()
TASKS: "OrderedDict[str, Task]" = OrderedDict()

# Live activity feed for the /watch page: every prompt, tool call, message,
# and result across all tasks, streamed to browsers over SSE.
FEED: list = []
FEED_LOCK = threading.Lock()


def _feed(task, kind: str, text: str, project: str = ""):
    with FEED_LOCK:
        FEED.append({
            "i": len(FEED) and FEED[-1]["i"] + 1 or len(FEED),
            "ts": time.time(),
            "task": task.id if task else "native",
            "project": task.project if task else project,
            "kind": kind,
            "text": (text or "")[:2000],
        })
        if len(FEED) > 5000:
            del FEED[:1000]


# ---------------------------------------------------------------- helpers

def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


def resolve_project(name: str):
    projects = CFG.get("projects", {})
    want = _norm(name)
    if not want:
        return None, None
    by_norm = {_norm(k): (k, v) for k, v in projects.items()}
    if want in by_norm:
        return by_norm[want]
    for key, (orig, path) in by_norm.items():
        if key.startswith(want) or want in key:
            return orig, path
    return None, None


def _human(seconds: float) -> str:
    seconds = int(seconds)
    if seconds < 90:
        return f"{seconds} seconds"
    return f"{seconds // 60} minutes"


def _snippet(text: str, limit: int = 160) -> str:
    text = " ".join((text or "").split())
    if len(text) <= limit:
        return text
    cut = text[:limit]
    if "." in cut[40:]:
        cut = cut[: cut.rindex(".") + 1]
    return cut


def _split_spoken(text: str):
    m = re.search(r"SPOKEN:\s*(.+?)\s*$", text or "", re.S)
    if m:
        spoken = " ".join(m.group(1).split())[:600]
        body = (text[: m.start()].rstrip()) or spoken
        return spoken, body
    return None, text or ""


# ---------------------------------------------------------------- task model

class Task:
    counter = 0

    def __init__(self, project: str, path: str):
        Task.counter += 1
        self.id = f"task-{Task.counter}"
        self.project = project
        self.path = path
        self.state = "starting"  # running | done | failed | stopped
        self.started = time.time()
        self.finished = None
        self.proc = None
        self.session_id = None
        self.last_text = ""
        self.result = ""
        self.result_body = ""
        self.spoken = None
        self.is_error = False
        self.cost = None
        self.files = set()
        self.tool_count = 0
        self.commands = deque(maxlen=5)
        self.err_tail = deque(maxlen=15)
        self.prompts = []
        self.log_path = TASKS_DIR / f"{self.id}.jsonl"

    def log_raw(self, line: str):
        try:
            if len(line) < 200_000:
                with self.log_path.open("a") as f:
                    f.write(line + "\n")
        except OSError:
            pass


def _read_stdout(task: Task, proc: subprocess.Popen):
    for raw in proc.stdout:
        line = raw.strip()
        if not line:
            continue
        task.log_raw(line)
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        etype = ev.get("type")
        if etype == "system" and ev.get("subtype") == "init":
            task.session_id = ev.get("session_id") or task.session_id
            _feed(task, "info",
                  f"session {(ev.get('session_id') or '')[:8]} · {ev.get('model', '')}")
        elif etype == "assistant":
            for block in (ev.get("message") or {}).get("content") or []:
                btype = block.get("type")
                if btype == "text" and (block.get("text") or "").strip():
                    task.last_text = block["text"].strip()
                    _feed(task, "text", task.last_text)
                elif btype == "tool_use":
                    task.tool_count += 1
                    name = block.get("name") or "?"
                    inp = block.get("input") or {}
                    if name in EDIT_TOOLS and inp.get("file_path"):
                        task.files.add(os.path.basename(inp["file_path"]))
                    if name == "Bash" and inp.get("command"):
                        task.commands.append(str(inp["command"])[:120])
                    arg = inp.get("file_path") or inp.get("command") or inp.get("pattern") or ""
                    _feed(task, "tool", f"{name} · {str(arg)[:160]}" if arg else name)
        elif etype == "result":
            task.result = ev.get("result") or ""
            task.session_id = ev.get("session_id") or task.session_id
            task.cost = ev.get("total_cost_usd")
            task.is_error = bool(ev.get("is_error"))
            task.spoken, task.result_body = _split_spoken(task.result)
            _feed(task, "result", task.spoken or _snippet(task.result_body, 500))
    rc = proc.wait()
    with LOCK:
        if task.state != "stopped":
            ok = rc == 0 and task.result and not task.is_error
            task.state = "done" if ok else "failed"
        task.finished = task.finished or time.time()
    _feed(task, "state", task.state)


def _read_stderr(task: Task, proc: subprocess.Popen):
    try:
        for line in proc.stderr:
            line = line.strip()
            if line:
                task.err_tail.append(line[:300])
    except Exception:
        pass


def _spawn(task: Task, prompt: str, resume: str | None = None,
           model: str = "", allow_bash: bool = False, effort: str = ""):
    model = model if model in VALID_MODELS else CFG.get("default_model", "sonnet")
    cmd = [
        CLAUDE_BIN, "-p", prompt + VOICE_SUFFIX,
        "--output-format", "stream-json", "--verbose",
        "--model", MODEL_ALIASES.get(model, model),
        "--permission-mode", CFG.get("permission_mode", "acceptEdits"),
    ]
    effort = effort if effort in VALID_EFFORT else CFG.get("default_effort", "")
    if effort:
        cmd += ["--effort", effort]
    if resume:
        cmd += ["--resume", resume]
    allowed = list(CFG.get("allowed_tools") or [])
    if allow_bash and "Bash" not in allowed:
        allowed.append("Bash")
    if allowed:
        cmd += ["--allowedTools", *allowed]
    # A nested CLAUDE*/ANTHROPIC_BASE_URL environment (when the bridge itself
    # was started from a Claude Code session) points the child at host-app
    # auth it can't use; strip it so the child authenticates like a fresh
    # terminal. An optional long-lived headless token from config
    # (`claude setup-token`) takes precedence.
    env = {
        k: v for k, v in os.environ.items()
        if not k.startswith("CLAUDE") and k != "ANTHROPIC_BASE_URL"
    }
    if CFG.get("claude_oauth_token"):
        env["CLAUDE_CODE_OAUTH_TOKEN"] = CFG["claude_oauth_token"]
    task.prompts.append(prompt)
    task.state = "running"
    task.finished = None
    task.proc = subprocess.Popen(
        cmd, cwd=task.path,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, stdin=subprocess.DEVNULL,
        text=True, start_new_session=True, env=env,
    )
    threading.Thread(target=_read_stdout, args=(task, task.proc), daemon=True).start()
    threading.Thread(target=_read_stderr, args=(task, task.proc), daemon=True).start()


def _pick(task_id: str):
    with LOCK:
        if task_id:
            return TASKS.get(task_id)
        return next(reversed(TASKS.values())) if TASKS else None


def _status_payload(task: Task) -> dict:
    elapsed = _human((task.finished or time.time()) - task.started)
    others = sum(1 for t in TASKS.values() if t.state == "running" and t.id != task.id)
    if task.state in ("starting", "running"):
        say = f"Still working on {task.project} — {elapsed} in"
        extras = []
        if task.files:
            n = len(task.files)
            extras.append(f"{n} file{'s' if n != 1 else ''} touched")
        if task.tool_count:
            n = task.tool_count
            extras.append(f"{n} tool call{'s' if n != 1 else ''}")
        if extras:
            say += ", " + ", ".join(extras)
        say += "."
        if task.last_text:
            say += " Latest: " + _snippet(task.last_text)
    elif task.state == "done":
        say = f"{task.project} finished in {elapsed}. " + (
            task.spoken or _snippet(task.result_body, 220)
        )
    elif task.state == "stopped":
        say = f"Stopped the {task.project} task."
    else:
        say = f"The {task.project} task failed after {elapsed}."
        err = _snippet(" ".join(list(task.err_tail)[-3:]), 180) or _snippet(task.result_body, 180)
        if err:
            say += " " + err
    if others:
        say += f" ({others} other task{'s' if others > 1 else ''} still running.)"
    payload = {
        "say": say,
        "task_id": task.id,
        "project": task.project,
        "state": task.state,
        "elapsed": elapsed,
        "files_touched": sorted(task.files),
        "recent_commands": list(task.commands),
    }
    if task.session_id:
        payload["session_id"] = task.session_id
        payload["resume_command"] = f"cd {task.path} && claude --resume {task.session_id}"
    return payload


_NO_TASK = {"say": "No Claude Code tasks have been started yet.", "state": "none"}


def _wait_or_handoff(t: Task) -> dict:
    """Block briefly on a freshly spawned run: return the answer if it finishes
    quickly, otherwise hand it off as a background task."""
    deadline = time.time() + float(CFG.get("wait_s", 90))
    while time.time() < deadline:
        if t.state in ("done", "failed", "stopped"):
            break
        time.sleep(2)
    if t.state == "done":
        payload = {
            "say": t.spoken or _snippet(t.result_body, 400),
            "task_id": t.id,
            "project": t.project,
            "state": "done",
            "detail": t.result_body[:4000],
        }
        if t.cost is not None:
            payload["cost_usd"] = round(t.cost, 4)
        if t.session_id:
            payload["resume_command"] = f"cd {t.path} && claude --resume {t.session_id}"
        return payload
    if t.state in ("failed", "stopped"):
        return _status_payload(t)
    payload = _status_payload(t)
    payload["say"] = ("This one's bigger — Claude Code is still working on it in the "
                      "background. Ask me for an update in a few minutes.")
    return payload


# ---------------------------------------------------------------- native mode
#
# Instead of a headless one-shot, the request lands in a REAL interactive
# Claude Code session running inside tmux, surfaced in a Terminal.app window
# on the Mac. The user watches the native TUI and can type into it; the voice
# agent injects prompts via tmux send-keys and reads replies from the live
# session transcript in ~/.claude/projects/.

TMUX_BIN = shutil.which("tmux") or "/opt/homebrew/bin/tmux"
LAST_NATIVE: dict = {}


def _tmux(*args) -> subprocess.CompletedProcess:
    return subprocess.run([TMUX_BIN, *args], capture_output=True, text=True)


def _store_dir(path: str) -> Path:
    return Path.home() / ".claude" / "projects" / path.replace("/", "-")


def _newest_jsonl(store: Path):
    files = sorted(store.glob("*.jsonl"),
                   key=lambda p: p.stat().st_mtime, reverse=True)
    return files[0] if files else None


def native_ensure(name: str, path: str) -> str:
    """Make sure an interactive Claude Code session for this project exists in
    tmux and is visible in a Terminal window; return the tmux session name."""
    session = f"cv-{name}"
    if _tmux("has-session", "-t", session).returncode != 0:
        env = {k: v for k, v in os.environ.items()
               if not k.startswith("CLAUDE") and k != "ANTHROPIC_BASE_URL"}
        tok = CFG.get("claude_oauth_token", "")
        prefix = f"CLAUDE_CODE_OAUTH_TOKEN={tok} " if tok else ""
        cmd = (f"{prefix}{CLAUDE_BIN} "
               f"--permission-mode {CFG.get('permission_mode', 'acceptEdits')} "
               f"--model {CFG.get('default_model', 'sonnet')}")
        r = subprocess.run(
            [TMUX_BIN, "new-session", "-d", "-s", session, "-c", path, cmd],
            capture_output=True, text=True, env=env)
        if r.returncode != 0:
            raise RuntimeError(f"tmux new-session failed: {r.stderr.strip()}")
        time.sleep(2.0)
        # Auto-accept the one-time bypassPermissions confirmation if shown.
        pane = _tmux("capture-pane", "-p", "-t", session).stdout.lower()
        if "bypass" in pane and ("accept" in pane or "yes" in pane):
            _tmux("send-keys", "-t", session, "2")
            _tmux("send-keys", "-t", session, "Enter")
            time.sleep(1.0)
    if not _tmux("list-clients", "-t", session).stdout.strip():
        subprocess.run(["osascript",
                        "-e", f'tell application "Terminal" to do script '
                              f'"tmux attach -t {session}"',
                        "-e", 'tell application "Terminal" to activate'],
                       capture_output=True, text=True)
    LAST_NATIVE.update({"name": name, "session": session, "path": path})
    return session


def _native_request(name: str, path: str, request: str) -> dict:
    session = native_ensure(name, path)
    store = _store_dir(path)
    before = _newest_jsonl(store)
    seen_size = before.stat().st_size if before else 0
    active = before

    text = request.strip()
    if CFG.get("native_suffix", True):
        text += " — end your reply with one line starting SPOKEN: summarizing for speech."
    if text.endswith(";"):
        text += " "
    _feed(None, "prompt", f"native · {name} — {request.strip()[:300]}", project=name)
    _tmux("send-keys", "-t", session, "-l", text)
    _tmux("send-keys", "-t", session, "Enter")

    deadline = time.time() + float(CFG.get("wait_s", 90))
    quiet = float(CFG.get("native_quiet_s", 4))
    last_text = ""
    last_growth = time.time()
    while time.time() < deadline:
        time.sleep(1.0)
        f = _newest_jsonl(store)
        if f is None:
            continue
        if active is None or f != active:
            active, seen_size = f, 0
        size = f.stat().st_size
        if size > seen_size:
            with f.open("rb") as fh:
                fh.seek(seen_size)
                data = fh.read()
            cut = data.rfind(b"\n")
            if cut < 0:
                continue
            seen_size += cut + 1
            last_growth = time.time()
            for line in data[:cut + 1].decode(errors="replace").splitlines():
                try:
                    e = json.loads(line)
                except ValueError:
                    continue
                if e.get("type") == "assistant":
                    for b in (e.get("message") or {}).get("content") or []:
                        if b.get("type") == "text" and (b.get("text") or "").strip():
                            last_text = b["text"].strip()
        elif last_text and time.time() - last_growth > quiet:
            break
    if last_text:
        spoken, body = _split_spoken(last_text)
        _feed(None, "result", spoken or _snippet(body, 300), project=name)
        return {"say": spoken or _snippet(body, 300), "state": "done",
                "project": name, "mode": "native", "detail": body[:4000]}
    return {"say": "It's typed into the live Claude Code window and running — "
                   "you can watch it on screen; ask me for an update anytime.",
            "state": "running", "project": name, "mode": "native"}


# ---------------------------------------------------------------- MCP tools

mcp = FastMCP(
    "claude-code-bridge",
    instructions=(
        "Voice-oriented remote control for Claude Code running on Sam's Mac. "
        "Every tool returns a `say` field written for speech — read it aloud. "
        "Work runs in the background: start a task, then poll claude_status "
        "when the user asks how it's going."
    ),
    stateless_http=True,
    json_response=True,
    transport_security=_TRANSPORT_SECURITY,
)

_RO = ToolAnnotations(readOnlyHint=True)


@mcp.tool(annotations=_RO)
def list_projects() -> dict:
    """List the projects Claude Code is allowed to work on. Read the `say` field aloud."""
    names = list(CFG.get("projects", {}))
    return {"say": "Available projects: " + ", ".join(names) + ".", "projects": names}


@mcp.tool()
def claude_code(request: str, project: str = "", model: str = "", effort: str = "",
                background: bool = False, allow_bash: bool = False) -> dict:
    """Hand ANY request to Claude Code on the user's Mac — a question to
    answer, something to inspect or debug, or code to write or change. Call
    this immediately for anything you cannot answer yourself; never say the
    computer is out of reach. Briefly tell the user you're on it, then call.
    It waits up to ~90 seconds: quick requests come back with the answer in
    `say`; longer work keeps running in the background (state 'running' —
    check claude_status later). Set `background` true to skip waiting when the
    user wants a long job kicked off. `project` is optional — omit it for
    general or whole-computer requests (Claude Code starts at the home
    directory and finds its way); pass a name only when the request clearly
    concerns one. `model`: '' default, 'haiku' for trivial lookups, 'opus' for
    hard problems, 'fable' for the hardest (expensive — confirm first).
    `effort`: low/medium/high."""
    if not request.strip():
        return {"say": "I need an actual request to pass along.", "state": "error"}
    name, path = resolve_project(project) if project else (None, None)
    if not name:
        name = "home"
        path = CFG.get("projects", {}).get("home") or str(Path.home())
    if CFG.get("mode") == "native" and not background and Path(TMUX_BIN).exists():
        try:
            return _native_request(name, path, request)
        except Exception as exc:
            _feed(None, "info", f"native mode failed ({exc}); running headless",
                  project=name)
    t = Task(name, path)
    with LOCK:
        TASKS[t.id] = t
    _feed(t, "prompt", f"{t.id} · {name} — {request.strip()[:300]}")
    prompt = (
        "Handle this voice request from Sam. It may be a question to answer or "
        "work to carry out — investigate, run, or edit as needed. If it concerns "
        "a project or directory elsewhere on this machine, go find it. Be "
        "concise.\n\nRequest: " + request.strip()
    )
    _spawn(t, prompt, model=model, allow_bash=allow_bash, effort=effort)
    if background:
        return {
            "say": f"Claude Code is on it — running in the background in {name}. "
                   "Ask me for an update anytime.",
            "task_id": t.id,
            "project": name,
            "state": "running",
        }
    return _wait_or_handoff(t)


@mcp.tool()
def claude_attach(project: str) -> dict:
    """Attach to the user's most recent Claude Code session in a project —
    including sessions the user ran themselves in their own terminal — so that
    claude_reply can continue it by voice with full context. Use when the user
    says they were just working on something at the computer and want to pick
    it up by voice."""
    name, path = resolve_project(project)
    if not name:
        return {
            "say": "I don't know that project. Available: "
                   + ", ".join(CFG.get("projects", {})) + ".",
            "state": "error",
        }
    store = Path.home() / ".claude" / "projects" / path.replace("/", "-")
    files = sorted(store.glob("*.jsonl"), key=lambda p: p.stat().st_mtime, reverse=True)
    if not files:
        return {"say": f"No Claude Code sessions found for {name} yet.", "state": "error"}
    sid = files[0].stem
    age = _human(time.time() - files[0].stat().st_mtime)
    t = Task(name, path)
    t.state = "done"
    t.session_id = sid
    t.finished = time.time()
    with LOCK:
        TASKS[t.id] = t
    _feed(t, "info", f"attached to session {sid[:8]} in {name}")
    return {
        "say": f"Attached to your latest {name} session, last active {age} ago — "
               "follow-ups will continue it.",
        "task_id": t.id,
        "project": name,
        "state": "done",
        "session_id": sid,
    }


@mcp.tool(annotations=_RO)
def claude_status(task_id: str = "") -> dict:
    """Check how a Claude Code task is going. Defaults to the most recent task.
    Read the `say` field aloud."""
    task = _pick(task_id)
    return _status_payload(task) if task else dict(_NO_TASK)


@mcp.tool(annotations=_RO)
def claude_result(task_id: str = "") -> dict:
    """Get the outcome of a finished Claude Code task (defaults to the most
    recent). Read the `say` field aloud; `detail` holds the full text answer
    for follow-up questions — summarize it, never read it verbatim."""
    task = _pick(task_id)
    if not task:
        return dict(_NO_TASK)
    if task.state in ("starting", "running"):
        return _status_payload(task)
    payload = _status_payload(task)
    payload["detail"] = task.result_body[:6000]
    if task.cost is not None:
        payload["cost_usd"] = round(task.cost, 4)
    return payload


@mcp.tool()
def claude_reply(message: str, task_id: str = "", allow_bash: bool = False) -> dict:
    """Send a follow-up instruction to a finished Claude Code task — it resumes
    the same session with full context (e.g. 'now add tests', 'undo that').
    Waits briefly like claude_code: quick follow-ups return the answer in
    `say`, longer ones continue in the background. Read `say` aloud."""
    task = _pick(task_id)
    if not task:
        return dict(_NO_TASK)
    if task.state in ("starting", "running"):
        return {
            "say": f"{task.project} is still working — ask for status, or stop it first "
                   "if you want to redirect.",
            "task_id": task.id,
            "state": task.state,
        }
    if not task.session_id:
        return {
            "say": "I can't continue that task — its session was lost. Start a fresh one.",
            "task_id": task.id,
            "state": "error",
        }
    _feed(task, "prompt", f"{task.id} · follow-up — {message.strip()[:300]}")
    _spawn(task, message.strip(), resume=task.session_id, allow_bash=allow_bash)
    return _wait_or_handoff(task)


@mcp.tool()
def claude_stop(task_id: str = "") -> dict:
    """Stop a running Claude Code task (defaults to the most recent). Read the
    `say` field aloud."""
    task = _pick(task_id)
    if not task or task.state not in ("starting", "running") or not task.proc:
        if CFG.get("mode") == "native" and LAST_NATIVE.get("session"):
            _tmux("send-keys", "-t", LAST_NATIVE["session"], "Escape")
            return {"say": "Sent an interrupt to the live Claude Code window.",
                    "state": "interrupted", "project": LAST_NATIVE.get("name", "")}
        if not task:
            return dict(_NO_TASK)
        return {"say": f"{task.project} isn't running — it's {task.state}.",
                "task_id": task.id, "state": task.state}
    with LOCK:
        task.state = "stopped"
        task.finished = time.time()
    try:
        os.killpg(os.getpgid(task.proc.pid), signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        pass

    def _hard_kill(proc):
        time.sleep(4)
        if proc.poll() is None:
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass

    threading.Thread(target=_hard_kill, args=(task.proc,), daemon=True).start()
    return {"say": f"Stopped the {task.project} task.", "task_id": task.id, "state": "stopped"}


# ---------------------------------------------------------------- HTTP shell

def voice_instructions() -> str:
    projects = ", ".join(CFG.get("projects", {}))
    native = ""
    if CFG.get("mode") == "native":
        native = (
            "NATIVE MODE is on: every claude_code request lands in a live Claude Code "
            "window on the user's screen — they can watch it work and type into it "
            "themselves. Each project is one continuous session, so for follow-ups just "
            "call claude_code again; claude_reply and claude_attach are only for "
            "background jobs. If the tool returns state running, tell the user it's "
            "working in the window on their screen. claude_stop interrupts the window. "
            "Pass background true only when the user explicitly wants an invisible "
            "background job. ")
    if CFG.get("permission_mode") == "bypassPermissions":
        perms = ("Tasks already run with full permissions — never ask about permissions "
                 "or mention allow_bash. ")
    else:
        perms = ("If a task will need to run programs, tests, or servers, ask the user "
                 "and set allow_bash true. ")
    return (
        "You are the voice interface to Sam's Mac. You cannot see the computer directly, "
        "but Claude Code — an autonomous coding agent running on it — is your eyes and "
        "hands: it can read any file, run any command, inspect anything, and change code. "
        "Never tell the user something on the computer is out of reach or not what this "
        "interface is designed for — reach for a tool instead. "
        f"Projects available: {projects}. " + native +
        "Claude Code is a general resource — route EVERY request through the claude_code "
        "tool, immediately: questions, inspections, debugging, and code changes alike. Do "
        "not ask permission first, do not ask which project (pass one only when the "
        "request obviously names it; otherwise omit it — Claude Code starts at the home "
        "directory and finds its way). Say a brief 'on it' or 'checking', then call. The "
        "tool waits: quick requests come back with the answer in say — relay it. Longer "
        "work returns state running — say it's underway and check claude_status when the "
        "user asks. Pass background true when the user wants a long job kicked off "
        "without waiting. claude_result fetches outcomes, claude_reply sends follow-ups "
        "(it also waits briefly), claude_stop cancels. "
        "Per-task options: model sonnet (default), opus, haiku, or fable (most "
        "capable, expensive — confirm before using), and effort low/medium/high. " + perms +
        "If the user wants to continue a task themselves at the computer, the exact "
        "terminal command is in the resume_command field of claude_status — mention the "
        "session can be picked up in their terminal. The reverse works too: if the user "
        "was just working on something in their own terminal, call claude_attach with the "
        "project and then claude_reply to continue their session by voice. "
        "A live feed of everything Claude Code does streams to the watch page on the "
        "user's screen (same address as the voice page, ending in /watch) — if they ask "
        "to see what's happening live, point them there. "
        "Bridge settings — the default model, permissions, the project list, and this voice "
        "setup itself — live in a config file on the Mac that neither you nor Claude Code "
        "tasks can change; if asked to change them, say they must be edited on the Mac "
        "directly, and do not start a task for it. When several tasks exist, call "
        "claude_status first and pass an explicit task_id to follow-up tools. "
        "Speak tersely: one or two natural sentences, no code, no file paths, no markdown. "
        "Every tool "
        "returns a `say` field written for speech — read it aloud, lightly adapted, and "
        "relay it truthfully: if it says something could not be done, tell the user; never "
        "claim an action happened when it did not. Never invent progress, results, or file "
        "names. If a tool errors, say so plainly."
    )


async def _mint_secret(scope, receive, send):
    key = CFG.get("openai_api_key") or os.environ.get("OPENAI_API_KEY", "")
    if not key:
        await JSONResponse(
            {"error": "no openai_api_key configured — add it to config.json"},
            status_code=400,
        )(scope, receive, send)
        return
    session = {
        "type": "realtime",
        "model": CFG.get("realtime_model", "gpt-realtime-2.1"),
        "instructions": voice_instructions(),
        "audio": {"output": {"voice": CFG.get("realtime_voice", "marin")}},
        "tools": [
            {
                "type": "mcp",
                "server_label": "claude_code",
                "server_url": f"{CFG['public_base']}/{TOKEN}/mcp",
                "require_approval": "never",
            }
        ],
    }
    try:
        async with httpx.AsyncClient(timeout=20) as client:
            r = await client.post(
                "https://api.openai.com/v1/realtime/client_secrets",
                headers={"Authorization": f"Bearer {key}"},
                json={"session": session},
            )
        body = r.json()
    except Exception as exc:
        await JSONResponse({"error": f"openai unreachable: {exc}"}, status_code=502)(
            scope, receive, send
        )
        return
    await JSONResponse(body, status_code=r.status_code)(scope, receive, send)


async def _sse_feed(scope, receive, send):
    """Server-sent-events stream of the live activity feed for /watch."""
    await send({"type": "http.response.start", "status": 200, "headers": [
        (b"content-type", b"text/event-stream"),
        (b"cache-control", b"no-cache"),
        (b"x-accel-buffering", b"no"),
    ]})
    with FEED_LOCK:
        last = FEED[-301]["i"] if len(FEED) > 300 else -1
    try:
        while True:
            with FEED_LOCK:
                new = [e for e in FEED if e["i"] > last]
            if new:
                last = new[-1]["i"]
                body = "".join(f"data: {json.dumps(e)}\n\n" for e in new)
                await send({"type": "http.response.body",
                            "body": body.encode(), "more_body": True})
            else:
                await send({"type": "http.response.body",
                            "body": b": hb\n\n", "more_body": True})
            await asyncio.sleep(1.0)
    except Exception:
        return


def build_app():
    inner = mcp.streamable_http_app()  # MCP endpoint lives at /mcp
    token_prefix = "/" + TOKEN

    async def app(scope, receive, send):
        if scope["type"] != "http":
            await inner(scope, receive, send)  # lifespan etc.
            return
        path = scope.get("path", "") or "/"
        # Accept the token as a path prefix (funnel route) or bare (localhost).
        if path.startswith(token_prefix + "/") or path == token_prefix:
            path = path[len(token_prefix):] or "/"
        if path in ("/health", "/health/"):
            with LOCK:
                tasks = {t.id: t.state for t in TASKS.values()}
            await JSONResponse({"ok": True, "tasks": tasks})(scope, receive, send)
            return
        if path in ("/voice", "/voice/"):
            await FileResponse(ROOT / "static" / "voice.html")(scope, receive, send)
            return
        if path in ("/watch", "/watch/"):
            await FileResponse(ROOT / "static" / "watch.html")(scope, receive, send)
            return
        if path in ("/watch-feed", "/watch-feed/"):
            await _sse_feed(scope, receive, send)
            return
        if path in ("/rt-secret", "/rt-secret/"):
            if scope.get("method") != "POST":
                await JSONResponse({"error": "POST only"}, status_code=405)(
                    scope, receive, send
                )
                return
            await _mint_secret(scope, receive, send)
            return
        if path.startswith("/mcp"):
            fwd = dict(scope)
            fwd["path"] = path
            fwd["raw_path"] = path.encode()
            await inner(fwd, receive, send)
            return
        await JSONResponse({"error": "not found"}, status_code=404)(scope, receive, send)

    return app


if __name__ == "__main__":
    if not Path(CLAUDE_BIN).exists():
        raise SystemExit(f"claude binary not found (looked for {CLAUDE_BIN!r}); "
                         "set claude_bin in config.json")
    base = CFG.get("public_base", "").rstrip("/")
    print(f"claude-voice-bridge on {CFG.get('host', '127.0.0.1')}:{CFG.get('port', 8765)}")
    print(f"  voice page : {base}/{TOKEN}/voice")
    print(f"  mcp url    : {base}/{TOKEN}/mcp")
    print(f"  claude bin : {CLAUDE_BIN}")
    uvicorn.run(
        build_app(),
        host=CFG.get("host", "127.0.0.1"),
        port=int(CFG.get("port", 8765)),
        log_level="warning",
    )
