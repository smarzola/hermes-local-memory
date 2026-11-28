from __future__ import annotations

import re


def normalize_line(value: str) -> str:
    """Normalize a card/fact line for duplicate detection.

    This is the single canonical normalization shared by consolidation,
    candidate review, and card review so dedupe behavior is identical
    everywhere: case-insensitive, whitespace-collapsed, punctuation-free,
    and blind to a leading ``preference:`` kind prefix.
    """

    normalized = value.casefold().strip()
    normalized = re.sub(r"^preference:\s*", "", normalized)
    normalized = re.sub(r"[^\w\s]+", " ", normalized)
    normalized = re.sub(r"\s+", " ", normalized)
    return normalized.strip()
