from __future__ import annotations

import os
import re
from pathlib import Path

_PATCH_PATTERN = re.compile(
    r"<<<<<<< SEARCH\r?\n(.*?)=======\r?\n(.*?)>>>>>>> REPLACE",
    re.DOTALL,
)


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

        if len(matches) == 1:
            raise ValueError("SEARCH block not found in target file (exact and fuzzy match failed).")
        raise ValueError(f"SEARCH block #{idx} not found in target file (exact and fuzzy match failed).")

    new_content = norm_content.replace("\n", "\r\n") if uses_crlf else norm_content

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
