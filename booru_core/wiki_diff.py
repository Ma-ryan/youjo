"""Wiki page diffing — port of Moebooru ``Danbooru.diff`` (lib/danbooru.rb).

Token-level LCS diff rendered with ``<del>``/``<ins>``.

Moebooru tokenizes both bodies with the pattern
``(?:<.+?>)|(?:\\p{Word}+)|(?:[ \\t]+)|(?:\\r?\\n)|(?:.+?)`` (HTML tags,
words, whitespace runs, newlines, then any single character), runs an LCS
context diff over the token arrays, and re-renders the old array with the
changes spliced in. This port keeps the same tokenization and output
semantics but uses ``difflib.SequenceMatcher`` (a true LCS) instead of
diff-lcs context hunks:

* newline tokens (old or new) render as ``↲<br>`` (Moebooru's
  ``TAG_NEWLINE`` → final ``<br>``);
* runs of deleted tokens are wrapped in a single ``<del>``;
* runs of inserted tokens are wrapped in a single ``<ins>``;
* every token is HTML-escaped (``&``, ``<``, ``>`` — Moebooru's
  ``escape_html``), so the result is safe to mark ``mark_safe``.

DoS guards (Moebooru has none of these; a wiki body is user-controlled):
the tag alternative is ``<[^>\\r\\n]+>`` — bounded per line, so a line
full of ``<`` without a ``>`` cannot backtrack quadratically across the
whole body — and bodies whose combined size exceeds ``_MAX_DIFF_CHARS``
fall back to a line-level diff (git-diff style) instead of tokenizing.
``autojunk=False`` (exact Moebooru semantics) is only used below the
token threshold; larger inputs use SequenceMatcher's default heuristic.
"""
from __future__ import annotations

import html
import re
from difflib import SequenceMatcher

# Same token classes as Moebooru's pattern, in the same priority order.
# The tag alternative must stay line-bounded: ``<.+?>`` backtracks
# O(n^2) on a line with many ``<`` and no ``>`` (same class of bug as the
# dtext ReDoS); ``<[^>\r\n]+>`` fails in O(line) at most.
_DIFF_TOKEN_RE = re.compile(r"<[^>\r\n]+>|\w+|[ \t]+|\r?\n|.")

#: Combined old+new size above which we stop tokenizing and diff by line.
_MAX_DIFF_CHARS = 256 * 1024

#: Below this many tokens per side keep ``autojunk=False`` (exact Moebooru
#: semantics); above it, difflib's default autojunk heuristic is used so
#: the LCS stays bounded on large, repetitive revisions.
_AUTOJUNK_TOKEN_THRESHOLD = 20000

_NEWLINE_MARK = "↲<br>"  # Moebooru TAG_NEWLINE ("↲\n") → TAG_BREAK ("<br>\n")


def _is_break(token: str) -> bool:
    return token in ("\n", "\r\n")


def _esc(token: str) -> str:
    # Moebooru escapes only & < > (text nodes only, no attributes).
    return html.escape(token, quote=False)


def _render_plain(tokens: list[str]) -> str:
    return "".join(
        _NEWLINE_MARK if _is_break(t) else _esc(t) for t in tokens
    )


def _render_marked(tokens: list[str], tag: str) -> str:
    """Wrap runs of non-newline tokens in one ``<del>``/``<ins>``."""
    out: list[str] = []
    run: list[str] = []

    def flush() -> None:
        if run:
            out.append(f"<{tag}>{_esc(''.join(run))}</{tag}>")
            del run[:]

    for t in tokens:
        if _is_break(t):
            flush()
            out.append(_NEWLINE_MARK)
        else:
            run.append(t)
    flush()
    return "".join(out)


def _render_line(line: str) -> str:
    """Render one equal diff line with the newline mark (if it has one)."""
    out = _esc(line.rstrip("\r\n"))
    if line.endswith(("\n", "\r")):
        out += _NEWLINE_MARK
    return out


def _render_line_op(lines: list[str], tag: str) -> str:
    """Render a deleted/inserted run of lines, one marked block per line
    (the token-level renderer emits a ``<del>``/``<ins>`` per maximal run
    of non-newline tokens, which for line units is one line at a time)."""
    parts: list[str] = []
    for line in lines:
        content = line.rstrip("\r\n")
        if content:
            parts.append(f"<{tag}>{_esc(content)}</{tag}>")
        if line.endswith(("\n", "\r")):
            parts.append(_NEWLINE_MARK)
    return "".join(parts)


def _wiki_diff_lines(old: str, new: str) -> str:
    """Line-level fallback for oversized bodies (git-diff style).

    Each element keeps its trailing newline (``splitlines(keepends=True)``)
    so equality matches the token-level newline semantics and per-line
    ``↲<br>`` rendering stays correct.
    """
    old_lines = old.splitlines(keepends=True)
    new_lines = new.splitlines(keepends=True)
    matcher = SequenceMatcher(None, old_lines, new_lines)

    parts: list[str] = []
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            parts.extend(_render_line(l) for l in old_lines[i1:i2])
        elif tag == "delete":
            parts.append(_render_line_op(old_lines[i1:i2], "del"))
        elif tag == "insert":
            parts.append(_render_line_op(new_lines[j1:j2], "ins"))
        else:  # replace
            parts.append(_render_line_op(old_lines[i1:i2], "del"))
            parts.append(_render_line_op(new_lines[j1:j2], "ins"))
    return "".join(parts)


def wiki_diff(old: str | None, new: str | None) -> str:
    """Rendered diff of two wiki bodies (Moebooru ``WikiPage#diff``)."""
    old = old or ""
    new = new or ""
    if len(old) + len(new) > _MAX_DIFF_CHARS:
        return _wiki_diff_lines(old, new)

    old_tokens = _DIFF_TOKEN_RE.findall(old)
    new_tokens = _DIFF_TOKEN_RE.findall(new)
    autojunk = (len(old_tokens) < _AUTOJUNK_TOKEN_THRESHOLD
                and len(new_tokens) < _AUTOJUNK_TOKEN_THRESHOLD)
    matcher = SequenceMatcher(None, old_tokens, new_tokens, autojunk=autojunk)

    parts: list[str] = []
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            parts.append(_render_plain(old_tokens[i1:i2]))
        elif tag == "delete":
            parts.append(_render_marked(old_tokens[i1:i2], "del"))
        elif tag == "insert":
            parts.append(_render_marked(new_tokens[j1:j2], "ins"))
        else:  # replace
            parts.append(_render_marked(old_tokens[i1:i2], "del"))
            parts.append(_render_marked(new_tokens[j1:j2], "ins"))
    return "".join(parts)
