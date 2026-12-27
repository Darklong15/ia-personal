"""Canonical local paths without following symbolic links or reparse points."""

import os
from pathlib import Path
import stat


class UnsafePathError(ValueError):
    """A local path cannot be resolved without accepting a redirection."""


def is_link(info: os.stat_result) -> bool:
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def canonical_unredirected_path(path: Path, *, allow_missing: bool = False) -> Path:
    """Resolve the existing prefix after inspecting each component without following links."""
    absolute = path.absolute()
    if ".." in absolute.parts or (os.name == "nt" and (
        (path.drive and not path.is_absolute())
        or any(part.endswith((" ", ".")) or ":" in part for part in absolute.parts[1:])
    )):
        raise UnsafePathError("unsafe path component")

    inspected = []
    for component in (*reversed(absolute.parents), absolute):
        try:
            info = component.lstat()
        except FileNotFoundError:
            if not allow_missing or not inspected:
                raise
            break
        if is_link(info):
            raise UnsafePathError("symbolic link or reparse point")
        inspected.append((component, info))

    existing, _ = inspected[-1]
    resolved = existing.resolve(strict=True)
    if resolved != existing:
        # NTFS can expand short names. Require the same volume, depth and
        # filesystem entry at every level before accepting a new spelling.
        if (os.name != "nt" or resolved.anchor.casefold() != existing.anchor.casefold()
                or len(resolved.parts) != len(existing.parts)):
            raise UnsafePathError("path changed during resolution")
        for canonical, (_, original_info) in zip((*reversed(resolved.parents), resolved), inspected):
            canonical_info = canonical.lstat()
            if (is_link(canonical_info) or not canonical_info.st_ino
                    or not os.path.samestat(original_info, canonical_info)):
                raise UnsafePathError("path changed during resolution")

    # Preserve the literal suffix for paths that will be created later.
    return resolved.joinpath(*absolute.parts[len(existing.parts):])
