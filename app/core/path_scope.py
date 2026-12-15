"""Literal directory boundaries shared by search and bulk operations.

Folder names may contain SQL LIKE wildcards. Callers must never interpolate a
raw path into a LIKE pattern; use the escaped pattern with ``ESCAPE '\\'``.
"""
from __future__ import annotations


def descendant_pattern(path: str) -> str:
    value = str(path).strip("/")
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "/%"


def within_sql(path_column: str, root_column: str) -> str:
    """SQL expression for internal column names, including the root itself."""
    return (
        f"({root_column}='' OR {path_column}={root_column} OR "
        f"substr({path_column},1,length({root_column})+1)={root_column}||'/')"
    )
