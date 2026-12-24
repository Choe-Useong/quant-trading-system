"""Orders may leave only from the folder that is marked as the live one.

Account keys are visible to every folder of this PC and the live settings are the same files everywhere, so a
copy (development folder, worktree, backup) could trade by accident. The mark is data/live_folder.json, which
git does not carry; it names its own folder, so a copied mark does not count. It is written once with
scripts/deploy_live_v2.py mark, or by hand: {"live_folder": "<absolute path of this folder>"}. Copies that hold
older code without this check are not covered.
"""
from __future__ import annotations

import json
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parents[1]
MARK = Path("data/live_folder.json")
_checked: Path | None = None  # Folder that passed in this process


class NotLiveFolderError(RuntimeError):
    """This folder must not send orders."""


def mark_problem(folder: Path) -> str | None:
    """Why the folder does not count as the live one, or None when it does."""
    path = folder / MARK
    try:
        marked = Path(json.loads(path.read_text(encoding="utf-8"))["live_folder"])
        if marked.is_absolute() and marked.samefile(folder):
            return None
        return f"{path} names another folder"
    except FileNotFoundError:
        return f"{path} or the folder it names does not exist"
    except (OSError, ValueError, KeyError, TypeError) as error:
        return f"{path} is not readable: {type(error).__name__}"


def write_mark(folder: Path) -> Path:
    if not folder.is_dir():
        raise NotLiveFolderError(f"No such folder: {folder}")
    if (folder / ".git").is_file():
        raise NotLiveFolderError(f"{folder} is a git worktree (development folder), not the live folder")
    path = folder / MARK
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"live_folder": str(folder.resolve())}, ensure_ascii=False), encoding="utf-8")
    return path


def require_live_folder() -> None:
    """Call before anything that changes an account: orders, leverage, margin mode.

    A pass counts for the whole process: a file briefly locked by a backup must not stop a run between two orders,
    where the unsent order would be recorded as one that may have been sent.
    """
    global _checked
    if _checked == ROOT_DIR:
        return
    problem = mark_problem(ROOT_DIR)
    if problem:
        raise NotLiveFolderError(f"No orders from this folder, it is not marked as the live folder: {problem}")
    _checked = ROOT_DIR
