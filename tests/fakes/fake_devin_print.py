"""Stand-in for `devin -p`. Behaviour comes from env FAKE_PRINT_* variables."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import time
from pathlib import Path


def main() -> None:
    args = sys.argv[1:]
    prompt_file = Path(args[args.index("--prompt-file") + 1])
    mode = os.environ.get("FAKE_PRINT_MODE", "ok")
    child = None
    if mode in ("hang", "linger"):
        child = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(30)"]
        )  # inherits stdout/stderr
    record = {
        "argv": args,
        "cwd": os.getcwd(),
        "prompt_file": str(prompt_file),
        "file_mode": stat.S_IMODE(prompt_file.stat().st_mode),
        "prompt": prompt_file.read_text(encoding="utf-8"),
        "extra": os.environ.get("FAKE_EXTRA"),
        "pid": os.getpid(),
        "grandchild": child.pid if child else None,
    }
    target = Path(os.environ["FAKE_PRINT_RECORD"])
    target.with_suffix(".tmp").write_text(json.dumps(record))
    target.with_suffix(".tmp").replace(target)
    if mode == "fail":
        sys.stderr.write("x" * 5000 + "boom: model unavailable\n")
        sys.exit(3)
    if mode == "hang":
        time.sleep(30)
    sys.stdout.buffer.write("  the answer: é\n\n".encode())  # bytes: no "\r\n" on Windows


if __name__ == "__main__":
    main()
