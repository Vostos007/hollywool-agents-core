import pathlib

SKIP = {".git", "__pycache__", "node_modules"}


def files(root="."):
    for p in pathlib.Path(root).rglob("*"):
        if p.is_file() and not (set(p.parts) & SKIP):
            yield p
