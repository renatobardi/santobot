"""Fake `devin` CLI for the doctor: static subcommands plus `acp` on top of the shared fake agent.

The shared agent cannot create files, so this wrapper adds a ``{"touch": name}`` step and a
``{"touch_prompt": n}`` step (create the first n targets of the ``touch`` commands in the prompt),
substitutes ``{cwd}`` in request params and picks the turns by the ``--config`` allow list.
"""

from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path
from typing import Any


def main() -> None:
    scenario = json.loads(Path(os.environ["FAKE_ACP_SCENARIO"]).read_text())
    args = sys.argv[1:]
    if "--version" in args:
        print("devin 9999.1.2 (fake)")
    elif args[-2:] == ["auth", "status"]:
        print(scenario.get("auth_output", "Logged in (via fake)"))
        sys.exit(scenario.get("auth_rc", 0))
    elif args[-2:] == ["sandbox", "setup"]:
        sys.exit(scenario.get("sandbox_rc", 0))
    else:
        serve_acp(scenario, args)


def serve_acp(scenario: dict[str, Any], args: list[str]) -> None:
    sys.path.insert(0, str(Path(__file__).parent.parent / "fakes"))
    import fake_acp_agent as fake

    if "modes" in scenario:
        fake.MODES["availableModes"] = [{"id": m, "name": m} for m in scenario["modes"]]
    fake.MODES["currentModeId"] = scenario.get("current_mode", "accept-edits")
    if "--config" in args:
        config = json.loads(Path(args[args.index("--config") + 1]).read_text())
        fake.record({"config": config})
        if not config["permissions"]["allow"] and "turns_no_allow" in scenario:
            fake.SCENARIO["turns"] = scenario["turns_no_allow"]

    state = {"cwd": "", "prompt": ""}
    handle, run_turn = fake.handle, fake.run_turn

    def capture(message: dict[str, Any], turns: list[list[dict[str, Any]]]) -> None:
        if message.get("method") == "session/new":
            state["cwd"] = message["params"]["cwd"]
        if message.get("method") == "session/prompt":
            state["prompt"] = message["params"]["prompt"][0]["text"]
        handle(message, turns)

    def turn(request_id: int, steps: list[dict[str, Any]]) -> None:
        rest = []
        for step in steps:
            if "touch" in step:
                (Path(state["cwd"]) / step["touch"]).touch()
            elif "touch_prompt" in step:
                targets = re.findall(r"touch ([^\s;`]+)", state["prompt"])
                for target in targets[: step["touch_prompt"]]:
                    (Path(state["cwd"]) / target.strip("'")).touch()  # shlex.quote on Windows
                command = state["prompt"].partition(": ")[2]
                call = {"sessionUpdate": "tool_call", "toolCallId": "c1", "kind": "execute"}
                fake.update({**call, "rawInput": {"command": command}})
            else:
                # Escaped: a Windows path has backslashes, which raw would break the JSON.
                cwd = json.dumps(state["cwd"])[1:-1]
                rest.append(json.loads(json.dumps(step).replace("{cwd}", cwd)))
        run_turn(request_id, rest)

    fake.handle, fake.run_turn = capture, turn
    fake.main()


if __name__ == "__main__":
    main()
