#!/usr/bin/env python3
"""Установка или снятие только собственного общего git pre-push."""
import argparse
import os
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parent.parent
LAUNCHER = '''#!/bin/sh
# hollywool-agents pre-push launcher v1
root=$(git rev-parse --show-toplevel) || exit 1
script="$root/install/git_pre_push.sh"
if [ ! -f "$script" ]; then
    echo 'pre-push: скрипт отсутствует в этой рабочей копии, пропущено'
    exit 0
fi
exec sh "$script" "$@"
'''


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--restore", action="store_true")
    args = parser.parse_args()
    result = subprocess.run(["git", "-C", str(ROOT), "rev-parse", "--git-common-dir"],
                            capture_output=True, text=True)
    if result.returncode:
        print("pre-push: не git-чекаут")
        return 1
    hooks = (ROOT / result.stdout.strip()) / "hooks"
    destination = hooks / "pre-push"
    actual = subprocess.run(["git", "-C", str(ROOT), "rev-parse", "--git-path", "hooks/pre-push"],
                            capture_output=True, text=True)
    if actual.returncode or (ROOT / actual.stdout.strip()).resolve() != destination.resolve():
        print("pre-push: нестандартный core.hooksPath, установка и снятие отменены")
        return 1
    ours = (not destination.is_symlink() and destination.is_file()
            and destination.read_text() == LAUNCHER)
    if args.restore:
        if ours:
            destination.unlink()
            print("pre-push: снят")
        elif destination.exists() or destination.is_symlink():
            print("pre-push: чужой хук не удалён")
            return 1
        else:
            print("pre-push: уже снят")
    elif ours:
        print("pre-push: уже установлен")
    elif destination.exists() or destination.is_symlink():
        print("pre-push: чужой хук не перезаписан")
        return 1
    else:
        hooks.mkdir(parents=True, exist_ok=True)
        try:
            fd = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o755)
        except FileExistsError:
            print("pre-push: хук уже занят, не перезаписан")
            return 1
        with os.fdopen(fd, "w") as hook:
            hook.write(LAUNCHER)
        print("pre-push: установлен")
    return 0


if __name__ == "__main__":
    sys.exit(main())
