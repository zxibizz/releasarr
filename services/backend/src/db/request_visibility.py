"""The SQL form of the rule saying which media requests a restricted user may see."""

from __future__ import annotations

from collections.abc import Sequence

from sqlalchemy import ColumnElement, or_

from src.domain import models


def visible_requests_clause(user_id: str, root_folders: Sequence[str]) -> ColumnElement[bool]:
    """Their own requests, or those whose root folder is exactly one of ``root_folders``.

    Folders are compared whole against the stored, separator-free path, so a
    request with no known folder is matched by its owner alone. Pass the folders
    as ``RequestScope`` keeps them.
    """

    own = models.MediaRequest.owner_user_id == user_id
    if not root_folders:
        return own
    return or_(own, models.MediaRequest.root_folder_path.in_(list(root_folders)))
