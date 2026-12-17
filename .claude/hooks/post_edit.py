#!/usr/bin/env python3
"""PostToolUse hook: runs ruff on edited .py files and reminds about CHANGELOG."""

import json
import subprocess
import sys
from pathlib import Path

# Force UTF-8 output so emojis don't crash on Windows cp1251 console.
sys.stdout.reconfigure(encoding="utf-8")
sys.stderr.reconfigure(encoding="utf-8")


def main() -> None:
    hook_input = json.loads(sys.stdin.read())

    tool_name = hook_input.get("tool_name", "")
    tool_input = hook_input.get("tool_input", {})

    if tool_name not in ("Edit", "Write", "MultiEdit"):
        sys.exit(0)

    file_path = tool_input.get("file_path", "")
    if not file_path or not file_path.endswith(".py"):
        sys.exit(0)

    abs_path = Path(file_path).resolve()
    folder = abs_path.parent
    messages = []

    # 1. ruff check
    try:
        result = subprocess.run(
            ["ruff", "check", str(abs_path), "--output-format=text"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=10,
        )
        if result.returncode != 0 and result.stdout:
            messages.append(f"[ruff] Issues in {abs_path.name}:\n{result.stdout.strip()}")
        else:
            messages.append(f"[ruff] {abs_path.name} OK")
    except FileNotFoundError:
        messages.append("[ruff] not found — pip install ruff")
    except subprocess.TimeoutExpired:
        messages.append("[ruff] timed out")

    # 2. README reminder
    if not (folder / "README.md").exists():
        messages.append(f"[hook] No README.md in {folder.name}/ — create one if adding public classes")
    else:
        messages.append(f"[hook] Update {folder.name}/README.md if public API changed")

    # 3. CHANGELOG reminder
    messages.append(f"[hook] Add CHANGELOG.md entry for {abs_path.name}")

    print("\n".join(messages))
    sys.exit(0)


if __name__ == "__main__":
    main()
