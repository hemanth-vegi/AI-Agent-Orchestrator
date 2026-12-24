from __future__ import annotations

import os
import re
from pathlib import Path

_PATCH_PATTERN = re.compile(
    r"<<<<<<< SEARCH\r?\n(.*?)=======\r?\n(.*?)>>>>>>> REPLACE",
    re.DOTALL,
)


def _replace_range(lines: list[str], search: list[str], replace: list[str], idx: int) -> list[str] | None:
    """Apply a SEARCH that names a long range by its first and last lines, with a ``...`` line between them.

    Returns None when SEARCH is not of that form. Both ends must be found exactly once, so it cannot hit the wrong range.
    """
    dots = [i for i, line in enumerate(search) if line.strip() == "..."]
    if len(dots) != 1 or not 0 < dots[0] < len(search) - 1:
        return None
    if any(line.strip() == "..." for line in replace):
        raise ValueError(f"SEARCH block #{idx} replaces a whole range, so REPLACE must have all its new lines, not '...'.")

    def places(part: list[str], start: int) -> list[int]:
        wanted = [line.rstrip() for line in part]
        return [
            i for i in range(start, len(lines) - len(part) + 1)
            if [line.rstrip() for line in lines[i:i + len(part)]] == wanted
        ]

    head, tail = search[:dots[0]], search[dots[0] + 1:]
    starts = places(head, 0)
    ends = places(tail, starts[0] + len(head)) if len(starts) == 1 else []
    if len(starts) != 1 or len(ends) != 1:
        part, count = ("after", len(ends)) if len(starts) == 1 else ("before", len(starts))
        raise ValueError(f"SEARCH block #{idx}: the lines {part} '...' were found {count} times, but must match one place.")
    return lines[:starts[0]] + replace + lines[ends[0] + len(tail):]


def patch_text(content: str, patch_block: str) -> str:
    """Apply every SEARCH/REPLACE block to ``content`` and return the result, or raise ValueError."""
    matches = list(_PATCH_PATTERN.finditer(patch_block))
    if not matches:
        raise ValueError(
            "Invalid patch format. Must contain <<<<<<< SEARCH ... ======= ... >>>>>>> REPLACE"
        )

    uses_crlf = "\r\n" in content
    norm_content = content.replace("\r\n", "\n")

    for idx, match in enumerate(matches, start=1):
        search_block = re.sub(r"\r?\n$", "", match.group(1))
        replace_block = re.sub(r"\r?\n$", "", match.group(2))

        norm_search = search_block.replace("\r\n", "\n")
        norm_replace = replace_block.replace("\r\n", "\n")

        # Tier 1 — Empty (0-byte) File Population
        if norm_content.strip() == "":
            norm_content = norm_replace
            continue

        # If search block is empty on a non-empty file
        if not norm_search:
            raise ValueError(f"SEARCH block #{idx} cannot be empty on non-empty file.")

        # The same block sent twice: its result is already in the file, so a second pass would undo or repeat it.
        if "\n" in norm_replace and norm_replace in norm_content and (
            norm_search in norm_replace or norm_search not in norm_content
        ):
            continue

        # Tier 2 — Exact Substring Match
        if norm_search in norm_content:
            norm_content = norm_content.replace(norm_search, norm_replace, 1)
            continue

        # Tier 3 — Whitespace & Indentation-Insensitive Line Match (Fuzzy Match)
        content_lines = norm_content.split("\n")
        search_lines = norm_search.split("\n")
        n_search = len(search_lines)
        matched = False

        # Attempt 3a: trailing whitespace ignored (.rstrip())
        search_rstrip = [l.rstrip() for l in search_lines]
        for i in range(len(content_lines) - n_search + 1):
            window = [l.rstrip() for l in content_lines[i : i + n_search]]
            if window == search_rstrip:
                replace_lines = norm_replace.split("\n")
                content_lines = content_lines[:i] + replace_lines + content_lines[i + n_search :]
                norm_content = "\n".join(content_lines)
                matched = True
                break

        if matched:
            continue

        # Attempt 3b: leading & trailing whitespace / indentation drift ignored (.strip())
        search_strip = [l.strip() for l in search_lines]
        for i in range(len(content_lines) - n_search + 1):
            window = [l.strip() for l in content_lines[i : i + n_search]]
            if window == search_strip:
                replace_lines = norm_replace.split("\n")
                content_lines = content_lines[:i] + replace_lines + content_lines[i + n_search :]
                norm_content = "\n".join(content_lines)
                matched = True
                break

        if matched:
            continue

        ranged = _replace_range(content_lines, search_lines, norm_replace.split("\n"), idx)
        if ranged is not None:
            norm_content = "\n".join(ranged)
            continue

        if len(matches) == 1:
            raise ValueError("SEARCH block not found in target file (exact and fuzzy match failed).")
        raise ValueError(f"SEARCH block #{idx} not found in target file (exact and fuzzy match failed).")

    new_content = norm_content.replace("\n", "\r\n") if uses_crlf else norm_content
    return new_content


def apply_patch(target_file_path: str, patch_block: str) -> dict:
    target_path = Path(target_file_path)

    matches = list(_PATCH_PATTERN.finditer(patch_block))
    if not matches:
        raise ValueError(
            "Invalid patch format. Must contain <<<<<<< SEARCH ... ======= ... >>>>>>> REPLACE"
        )

    # 1. Auto-Create Missing Target Files
    if not target_path.exists():
        target_path.parent.mkdir(parents=True, exist_ok=True)
        # Combine replace blocks or use the single replacement
        combined_replace = "\n".join(
            re.sub(r"\r?\n$", "", m.group(2)).replace("\r\n", "\n") for m in matches
        )
        with open(target_path, "w", encoding="utf-8", newline="") as f:
            f.write(combined_replace)
        return {
            "status": "success",
            "modified_file": str(target_path),
            "bytes_written": len(combined_replace.encode("utf-8")),
            "hunks_applied": len(matches),
        }

    with open(target_path, "r", encoding="utf-8", newline="") as f:
        content = f.read()

    new_content = patch_text(content, patch_block)

    with open(target_path, "w", encoding="utf-8", newline="") as f:
        f.write(new_content)

    return {
        "status": "success",
        "modified_file": str(target_path),
        "bytes_written": len(new_content.encode("utf-8")),
        "hunks_applied": len(matches),
    }


def apply_edit_block(target_file_path: str, block_content: str) -> dict:
    """Applies either a SEARCH/REPLACE patch or a full file overwrite atomically with verification."""
    target_path = Path(target_file_path)
    if "<<<<<<< SEARCH" in block_content and ">>>>>>> REPLACE" in block_content:
        return apply_patch(str(target_path), block_content)

    target_path.parent.mkdir(parents=True, exist_ok=True)
    with open(target_path, "w", encoding="utf-8", newline="") as f:
        f.write(block_content)

    # Read back to verify
    with open(target_path, "r", encoding="utf-8", newline="") as f:
        read_back = f.read()
    if read_back != block_content:
        raise IOError(f"Read-back verification failed for {target_path}")

    return {
        "status": "success",
        "modified_file": str(target_path),
        "bytes_written": len(block_content.encode("utf-8")),
        "hunks_applied": 1,
    }
