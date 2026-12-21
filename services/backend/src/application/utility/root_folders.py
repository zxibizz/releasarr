"""Which root folder a library title sits in, and how a root folder path is written down."""

from __future__ import annotations

from src.application.interfaces.arr import ArrRootFolder


def normalise_root_folder(path: str) -> str:
    """A root folder path without its trailing separator, as releasarr stores and compares it."""

    return path.rstrip("/\\") or path


def _configured_root(path: str | None, folders: list[ArrRootFolder]) -> str | None:
    """The configured root folder ``path`` is, or sits under, spelled as the *arr spells it.

    The *arr reports a root folder with or without a trailing separator depending
    on how it was entered, and the picker matches the current folder against the
    configured ones by string, so the answer is always one of theirs.
    """

    if not path:
        return None
    target = normalise_root_folder(path)
    best: str | None = None
    for folder in folders:
        root = normalise_root_folder(folder.path)
        if (target == root or target.startswith(f"{root}/")) and (
            best is None or len(root) > len(normalise_root_folder(best))
        ):
            best = folder.path
    return best


def root_folder_of(
    path: str | None, reported_root: str | None, folders: list[ArrRootFolder]
) -> str | None:
    """Which root folder a series or movie is in, going by what the *arr says of it."""

    return (
        _configured_root(reported_root, folders) or _configured_root(path, folders) or reported_root
    )


def stored_root_folder(
    path: str | None, reported_root: str | None, folders: list[ArrRootFolder]
) -> str | None:
    """:func:`root_folder_of` in the form kept on a request, or None if the *arr says nothing."""

    root = root_folder_of(path, reported_root, folders)
    return normalise_root_folder(root) if root else None


__all__ = ["normalise_root_folder", "root_folder_of", "stored_root_folder"]
