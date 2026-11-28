# Copyright 2026 Exabeam, Inc.
# SPDX-License-Identifier: Apache-2.0

"""Invisible-character (ASCII/Unicode smuggling) detection for security analysis.

Hidden code points — zero-width spaces, bidi overrides, tag characters, C0/C1
controls — are the standard way to sneak instructions past human reviewers and
regex-based screens. ``core/injection.py`` matches *visible* injection text; a
phrase such as "ignore previous instructions" spliced with zero-width spaces
defeats every one of its patterns. This module is the complementary signal: it
scans for code points that have no legitimate use inside a telemetry value and
reports which *classes* of them are present.

This is a **flag-only** detector. observra's role is security signal in the
telemetry stream, not control, so the text is never mutated — callers stamp
``has_smuggling_patterns`` / ``smuggling_patterns`` / ``smuggling_char_count``
on the event next to the existing injection markers and leave the payload alone.

Code-point table
----------------
Ported from the ``_SMUGGLE_RANGES`` strip set of socxen's input canonicalizer
(``plugin/connector/canonicalize.py`` in the Exabeam ``raffkin`` repository,
Apache-2.0), which was curated on the rule "no legitimate use inside a value".
The ranges below are the same set, grouped into marker classes. Like socxen we
deliberately do NOT flag code points with real linguistic use — ZWNJ/ZWJ (Indic
scripts, emoji sequences), LRM/RLM/ALM (bidi text), the emoji variation
selectors U+FE00–FE0F, soft hyphen, Mongolian/Khmer format controls, NBSP, and
the line/paragraph separators U+2028/2029 — because ZWJ alone fires on ordinary
emoji and would turn a precise detector into noise.

Implementation notes: one pass over the string (a single compiled character
class, so the scan runs in C and Python work is proportional to hits), pure
stdlib, never raises.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from enum import Enum
from functools import lru_cache
from typing import Any

logger = logging.getLogger(__name__)


class SmugglingMarker(Enum):
    """Invisible-character class names stamped into ``smuggling_patterns``."""

    ZERO_WIDTH = "ZERO_WIDTH"
    BIDI_CONTROL = "BIDI_CONTROL"
    INVISIBLE_OPERATOR = "INVISIBLE_OPERATOR"
    FORMAT_CONTROL = "FORMAT_CONTROL"
    INTERLINEAR_ANNOTATION = "INTERLINEAR_ANNOTATION"
    TAG_CHARS = "TAG_CHARS"
    VARIATION_SELECTOR_SUPPLEMENT = "VARIATION_SELECTOR_SUPPLEMENT"
    C0_CONTROL = "C0_CONTROL"
    C1_CONTROL = "C1_CONTROL"


# Inclusive (first, last, class) ranges. Mirrors socxen's ``_SMUGGLE_RANGES``
# one-to-one; only the grouping into classes is observra's.
_SMUGGLE_RANGES: tuple[tuple[int, int, SmugglingMarker], ...] = (
    # C0 controls, keeping \t (0x09), \n (0x0A) and \r (0x0D); 0x7F is DEL
    (0x0000, 0x0008, SmugglingMarker.C0_CONTROL),
    (0x000B, 0x000C, SmugglingMarker.C0_CONTROL),
    (0x000E, 0x001F, SmugglingMarker.C0_CONTROL),
    (0x007F, 0x007F, SmugglingMarker.C0_CONTROL),
    # C1 controls
    (0x0080, 0x009F, SmugglingMarker.C1_CONTROL),
    # ZERO WIDTH SPACE and ZERO WIDTH NO-BREAK SPACE (BOM)
    (0x200B, 0x200B, SmugglingMarker.ZERO_WIDTH),
    (0xFEFF, 0xFEFF, SmugglingMarker.ZERO_WIDTH),
    # bidi embeddings / overrides (LRE..RLO) and isolates (LRI..PDI)
    (0x202A, 0x202E, SmugglingMarker.BIDI_CONTROL),
    (0x2066, 0x2069, SmugglingMarker.BIDI_CONTROL),
    # WORD JOINER + invisible math operators (function application, invisible
    # times / separator / plus)
    (0x2060, 0x2064, SmugglingMarker.INVISIBLE_OPERATOR),
    # deprecated format controls (inhibit/activate symmetric swapping, Arabic
    # form shaping, national digit shapes)
    (0x206A, 0x206F, SmugglingMarker.FORMAT_CONTROL),
    # interlinear annotation anchor / separator / terminator
    (0xFFF9, 0xFFFB, SmugglingMarker.INTERLINEAR_ANNOTATION),
    # tag characters (invisible ASCII clones — the classic "hidden prompt" channel)
    (0xE0000, 0xE007F, SmugglingMarker.TAG_CHARS),
    # variation selectors SUPPLEMENT (the emoji selectors U+FE00–FE0F are kept)
    (0xE0100, 0xE01EF, SmugglingMarker.VARIATION_SELECTOR_SUPPLEMENT),
)

# Class order for the stamped list — fixed (enum declaration order) so the same
# input always yields the same ``smuggling_patterns`` regardless of where in the
# text each class first appears.
_MARKER_ORDER: dict[SmugglingMarker, int] = {m: i for i, m in enumerate(SmugglingMarker)}


@lru_cache(maxsize=None)
def _codepoint_classes() -> dict[int, SmugglingMarker]:
    """Return the code point → class lookup table built from ``_SMUGGLE_RANGES``."""
    return {cp: marker for lo, hi, marker in _SMUGGLE_RANGES for cp in range(lo, hi + 1)}


@lru_cache(maxsize=None)
def get_smuggling_pattern() -> re.Pattern[str]:
    """Return the compiled character class matching every flagged code point.

    Built from ``_SMUGGLE_RANGES`` so the table stays the single source of truth.
    A plain character class has no quantifiers, so there is no ReDoS surface.
    """
    parts = [f"\\U{lo:08X}-\\U{hi:08X}" if lo != hi else f"\\U{lo:08X}" for lo, hi, _ in _SMUGGLE_RANGES]
    return re.compile("[" + "".join(parts) + "]")


@dataclass(frozen=True, slots=True)
class SmugglingScan:
    """Result of one pass over a string.

    Attributes:
        patterns: Class names present, in fixed ``SmugglingMarker`` order
            (e.g. ``["ZERO_WIDTH", "TAG_CHARS"]``). Empty when clean.
        count: Total number of flagged code points found (the figure socxen
            would have stripped). ``0`` when clean.
    """

    patterns: list[str]
    count: int

    @property
    def found(self) -> bool:
        return self.count > 0


_CLEAN = SmugglingScan(patterns=[], count=0)


def scan_smuggling(text: Any) -> SmugglingScan:
    """Scan ``text`` for invisible-character smuggling in a single pass.

    Args:
        text: Text to analyze. ``None`` and non-string values are treated as clean.

    Returns:
        A ``SmugglingScan``; never raises.
    """
    if not isinstance(text, str) or not text:
        return _CLEAN
    try:
        classes = _codepoint_classes()
        seen: set[SmugglingMarker] = set()
        count = 0
        for match in get_smuggling_pattern().finditer(text):
            count += 1
            seen.add(classes[ord(match.group())])
        if not count:
            return _CLEAN
        patterns = [m.value for m in sorted(seen, key=_MARKER_ORDER.__getitem__)]
        logger.debug("Smuggling patterns detected: %s (%d code points)", patterns, count)
        return SmugglingScan(patterns=patterns, count=count)
    except Exception:  # pragma: no cover — defensive; detection must never break event creation
        logger.debug("Smuggling scan failed; treating text as clean", exc_info=True)
        return _CLEAN


def detect_smuggling_patterns(text: Any) -> list[str]:
    """Detect invisible-character smuggling classes in text.

    The flag-only counterpart of ``detect_injection_patterns``.

    Args:
        text: Text to analyze (can be None)

    Returns:
        List of matched class names (e.g. ``["ZERO_WIDTH", "BIDI_CONTROL"]``)
    """
    return scan_smuggling(text).patterns


def smuggling_markers(text: Any) -> dict[str, Any]:
    """Return the event-data markers for ``text``, in the shape of the injection markers.

    Always returns all three keys so every scanned event has a uniform schema::

        {"has_smuggling_patterns": False, "smuggling_patterns": None, "smuggling_char_count": None}
        {"has_smuggling_patterns": True, "smuggling_patterns": ["ZERO_WIDTH"], "smuggling_char_count": 3}
    """
    scan = scan_smuggling(text)
    return {
        "has_smuggling_patterns": scan.found,
        "smuggling_patterns": scan.patterns if scan.found else None,
        "smuggling_char_count": scan.count if scan.found else None,
    }
