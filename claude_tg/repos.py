"""Find the owner's git repos on disk, for /allow.

Only folders under config's repo_roots are searched, two levels deep, so no path ever comes from
Telegram. Each repo's name is read straight from .git/config (the origin remote), like
identity.repo_name but without running git for every folder.
"""
from __future__ import annotations

import os
import re
from pathlib import Path

from .identity import name_from_remote

SKIP = {"node_modules", ".git", ".venv", "venv", "__pycache__", ".claude", "build", "dist"}


def origin_name(folder: Path) -> str | None:
    """The repo name of a main checkout (a folder with a .git directory), or None."""
    cfg = folder / ".git" / "config"
    try:
        text = cfg.read_text(errors="replace")
    except OSError:
        return None
    m = re.search(r'(?ms)^\[remote "origin"\][^\[]*?^\s*url\s*=\s*(\S+)', text)
    return name_from_remote(m.group(1)) if m else folder.name


def find_repos(roots: list[str], depth: int = 2) -> dict[str, list[str]]:
    """Repo name -> folders holding a main checkout of it, under the given roots."""
    found: dict[str, list[str]] = {}

    def visit(folder: Path, level: int) -> None:
        if (folder / ".git").is_dir():
            name = origin_name(folder)
            if name:
                found.setdefault(name, []).append(str(folder))
            return  # don't look inside a repo for more repos
        if level >= depth:
            return
        try:
            children = sorted(p for p in folder.iterdir() if p.is_dir() and not p.is_symlink())
        except OSError:
            return
        for child in children:
            if child.name in SKIP or child.name.startswith("."):
                continue
            visit(child, level + 1)

    for root in roots:
        r = Path(os.path.expanduser(root))
        if r.is_dir():
            for child in sorted(p for p in r.iterdir() if p.is_dir() and not p.is_symlink()):
                if child.name not in SKIP and not child.name.startswith("."):
                    visit(child, 1)
    for folders in found.values():
        folders.sort(key=lambda f: (len(f), f))  # the shortest path first: usually the main checkout
    return found
