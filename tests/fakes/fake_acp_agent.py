"""Scripted stand-in for `devin acp`, modelled on real transcripts.

Behaviour comes from the JSON file named by FAKE_ACP_SCENARIO. Everything received
is appended to the scenario's "record" file (JSON lines) for the tests to inspect.
"""

from __future__ import annotations

import json
import os
import queue
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any

SCENARIO: dict[str, Any] = json.loads(Path(os.environ["FAKE_ACP_SCENARIO"]).read_text())
SESSION_ID = "steady-chips"
MODES = {
    "currentModeId": "accept-edits",
    "availableModes": [{"id": m, "name": m} for m in ("accept-edits", "ask", "plan")],
}

current = {"session": SESSION_ID}
lock = threading.Lock()
cancelled = threading.Event()
replies: dict[str, queue.Queue[dict[str, Any]]] = {}


def record(entry: dict[str, Any]) -> None:
    with lock, open(SCENARIO["record"], "a") as out:
        out.write(json.dumps(entry) + "\n")


def send(*messages: dict[str, Any]) -> None:
    with lock:
        sys.stdout.write("".join(json.dumps({"jsonrpc": "2.0", **m}) + "\n" for m in messages))
        sys.stdout.flush()


def update(payload: dict[str, Any], session_id: str | None = None) -> None:
    params = {"sessionId": session_id or current["session"], "update": payload}
    send({"method": "session/update", "params": params})


def spawn_grandchild() -> None:
    child = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"]
    )  # inherits our stdout
    record({"grandchild": child.pid})


def run_turn(request_id: int, steps: list[dict[str, Any]]) -> None:
    for step in steps:
        if "update" in step:
            update(step["update"], step.get("session"))
        elif "notify" in step:
            send({"method": step["notify"], "params": {}})
        elif "raw" in step:
            with lock:
                sys.stdout.write(step["raw"] + "\n")
                sys.stdout.flush()
        elif "request" in step:
            rid = str(uuid.uuid4())
            replies[rid] = queue.Queue()
            params = {"sessionId": current["session"], **step.get("params", {})}
            send({"id": rid, "method": step["request"], "params": params})
            if not step.get("nowait"):
                reply = replies[rid].get(timeout=10)
                record({"reply_to": step["request"], "id_echoed": rid, "reply": reply})
        elif "sleep" in step:
            time.sleep(step["sleep"])
        elif "grandchild" in step:
            spawn_grandchild()
        elif "exit" in step:
            os._exit(step["exit"])
        elif "hang" in step:
            cancelled.wait(10)
    stop = "cancelled" if cancelled.is_set() else "end_turn"
    send({"id": request_id, "result": {"stopReason": stop, "usage": {"totalTokens": 7}}})


def handle(message: dict[str, Any], turns: list[list[dict[str, Any]]]) -> None:
    method, rid = message.get("method"), message.get("id")
    if method is None:
        replies[str(rid)].put(message)
    elif method == "initialize":
        capabilities = {"loadSession": SCENARIO.get("load_session", True)}
        send({"method": "_cognition.ai/mcp/serversChanged", "params": {}})
        send({"id": rid, "result": {"protocolVersion": 1, "agentCapabilities": capabilities}})
    elif method == "session/new":
        current["session"] = SESSION_ID
        update({"sessionUpdate": "current_mode_update", "currentModeId": "accept-edits"})
        result = {"sessionId": SESSION_ID, "modes": MODES, **SCENARIO.get("session", {})}
        send({"id": rid, "result": result})
    elif method == "session/load":
        current["session"] = message["params"]["sessionId"]
        for payload in SCENARIO.get("replay", []):
            update(payload)
        if SCENARIO.get("load_error"):
            send({"id": rid, "error": {"code": -32002, "message": "session not found"}})
        else:
            # One write, so the client has the next notification buffered with the response.
            messages: list[dict[str, Any]] = [{"id": rid, "result": {"modes": MODES}}]
            for payload in SCENARIO.get("after_load", []):
                params = {"sessionId": current["session"], "update": payload}
                messages.append({"method": "session/update", "params": params})
            send(*messages)
    elif method == "session/set_mode":
        update(
            {"sessionUpdate": "current_mode_update", "currentModeId": message["params"]["modeId"]}
        )
        send({"id": rid, "result": {}})
    elif method == "session/prompt":
        cancelled.clear()
        steps = turns.pop(0) if turns else []
        threading.Thread(target=run_turn, args=(rid, steps), daemon=True).start()
    elif method == "session/cancel":
        cancelled.set()


def main() -> None:
    env = {k: os.environ.get(k) for k in ("DEVIN_SANDBOX", "FAKE_EXTRA", "HOME")}
    record({"argv": sys.argv[1:], "env": env, "pid": os.getpid()})
    sys.stderr.write("noisy log line\n" * SCENARIO.get("stderr_lines", 0))
    sys.stderr.flush()
    turns = list(SCENARIO.get("turns", []))
    for line in sys.stdin:
        message = json.loads(line)
        record({"recv": message})
        handle(message, turns)
    if SCENARIO.get("ignore_eof"):
        spawn_grandchild()
        time.sleep(30)


if __name__ == "__main__":
    main()
