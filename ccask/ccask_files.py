#!/usr/bin/env python3
"""Apply native Windows filesystem operations for the local Claude plugin."""

from pathlib import Path
import sys

import ccask_common as common


def state_path(value):
    path = Path(value)
    base = common.state_dir()
    if not path.is_absolute() or not path.is_relative_to(base):
        raise ValueError("Expected a path inside the ccask state directory.")
    parts = path.relative_to(base).parts
    if (not parts or ".." in parts or parts[0] not in ("sessions", "inbox", "outbox", "delivered")
            or any(part.endswith((" ", ".")) or common.reserved_windows_name(part) for part in parts)):
        raise ValueError("Expected a safe ccask queue path.")
    common.fcntl.verify_path(path)
    return path


def main(argv):
    if not common.WINDOWS or not argv:
        return 2
    command, *entries = argv
    try:
        paths = [state_path(entry) for entry in entries]
        if command == "mkdir" and paths:
            for path in paths:
                common.ensure_dir(path)
        elif command == "rename" and len(paths) == 2 and paths[0].parent == paths[1].parent:
            common.replace_file(*paths)
        elif command == "remove" and len(paths) == 1:
            paths[0].unlink(missing_ok=True)
        else:
            return 2
    except (OSError, ValueError):
        print("The ccask state file operation failed.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
