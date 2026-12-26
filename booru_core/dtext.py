"""
DText — Moebooru's comment markup, ported from ``moebooru/lib/dtext.rb``.

Danbooru's text-formatting language: a mishmash of Textile, MediaWiki and
BBCode (documented in Moebooru's ``help/dtext`` page).

Pipeline (same order as the Ruby original):
  1. normalize newlines (CRLF/CR → LF, collapse 3+ LF to 2)
  2. HTML-escape the whole body (user content can therefore never inject
     markup — only the substitutions below introduce tags)
  3. line level: ``h1.``–``h6.`` headers and ``*``/``**`` bullet lists
  4. inline: ``[[wiki]]``, ``{{tags}}``, ``[b]``/``[i]``, ``post #N`` /
     ``comment #N`` / ``forum #N`` / ``pool #N`` references,
     ``[spoiler]``/``[spoiler=..]`` (single and multi line), ``[quote]``,
     and URL auto-linking (bare, ``<<url>>``, ``<<url|label>>``,
     ``"label":url``, plus the ``ttp``-typo fix)
  5. newline cleanup around block tags, then remaining LF → ``<br>``

The Ruby version emits deliberately sloppy HTML and lets Nokogiri repair it
(unclosed ``<li>``/``<ul>``/``<div>``). This port emits well-formed HTML
directly, so no HTML-repair pass is needed.

Deliberate youjo deviations from the original (documented in tests):
* link targets use youjo URL schemes (``/wiki/?title=``, ``/?tags=``,
  ``/post/N/``, ``/comment/N/``, ``/forum/N/``, ``/pool/N/``) instead of
  ``/wiki/show?title=`` etc.
* ``&`` inside generated hrefs stays entity-escaped (``&amp;``), which is
  strictly more correct than Nokogiri's bare ``&`` re-serialization.
"""
from __future__ import annotations

import html
import re
from urllib.parse import quote

# ---------------------------------------------------------------------------
# youjo URL schemes for auto-linked references
# ---------------------------------------------------------------------------

_WIKI_HREF = "/wiki/?title="
_TAGS_HREF = "/?tags="
_POST_HREF = "/post/%d/"
_COMMENT_HREF = "/comment/%d/"
_FORUM_HREF = "/forum/%d/"
_POOL_HREF = "/pool/%d/"

# ---------------------------------------------------------------------------
# line level
# ---------------------------------------------------------------------------

_LIST_LINE_RE = re.compile(r"^(\*+)\s+(.*)$")
_HEADER_RE = re.compile(r"^(h[1-6])\.\s*(.+)$")


def _parse_lines(text: str) -> str:
    """Headers + bullet lists.

    Consecutive list lines become one well-formed ``<ul>`` chunk (no
    internal newlines, so the later LF→``<br>`` pass can't inject breaks
    between list items); a non-list line closes any open list first.
    """
    out: list[str] = []
    chunk: list[str] = []
    levels: list[bool] = []  # levels[i] = a <li> is open at depth i+1

    def end_chunk() -> None:
        for open_li in reversed(levels):
            if open_li:
                chunk.append("</li>")
            chunk.append("</ul>")
        del levels[:]
        if chunk:
            out.append("".join(chunk))
            del chunk[:]

    for line in text.split("\n"):
        m = _LIST_LINE_RE.match(line)
        # ``*`` with no content is not a list item in DText either.
        if m and not m.group(2).strip():
            m = None
        if m:
            n = min(len(m.group(1)), 10)
            content = m.group(2)
            while len(levels) < n:
                chunk.append("<ul>")
                levels.append(False)
            while len(levels) > n:
                if levels.pop():
                    chunk.append("</li>")
                chunk.append("</ul>")
            if levels[n - 1]:
                chunk.append("</li>")
                levels[n - 1] = False
            chunk.append("<li>")
            chunk.append(content)
            levels[n - 1] = True
        else:
            end_chunk()
            h = _HEADER_RE.match(line)
            if h:
                level = h.group(1)[1]
                out.append(f"<h{level}>{h.group(2)}</h{level}>")
            else:
                out.append(line)
    end_chunk()
    return "\n".join(out)


# ---------------------------------------------------------------------------
# inline
# ---------------------------------------------------------------------------

def _wiki_link(title_label: str) -> str:
    data = title_label.split("|", 1)
    title = data[0]
    label = data[1] if len(data) > 1 else title
    t = quote(html.unescape(title).replace(" ", "_"), safe="")
    return f'<a href="{_WIKI_HREF}{t}">{label}</a>'


def _tags_link(tags: str) -> str:
    t = quote(html.unescape(tags), safe="")
    return f'<a href="{_TAGS_HREF}{t}">{tags}</a>'


def _safe_id_link(href_fmt: str, m: re.Match) -> str:
    # Guard against Python 3.11+ 4300-digit int() DoS and non-64-bit IDs.
    raw = m.group(2).lstrip("0") or "0"
    if len(raw) > 19:
        return m.group(1)
    return f'<a href="{href_fmt % int(raw)}">{m.group(1)}</a>'


def _post_link(m: re.Match) -> str:
    return _safe_id_link(_POST_HREF, m)


def _comment_link(m: re.Match) -> str:
    return _safe_id_link(_COMMENT_HREF, m)


def _forum_link(m: re.Match) -> str:
    return _safe_id_link(_FORUM_HREF, m)


def _pool_link(m: re.Match) -> str:
    return _safe_id_link(_POOL_HREF, m)


_SPOILER_WARNING = (
    '<span class="spoiler js-comment--spoiler">'
    '<span class="spoilerwarning">{label}</span></span>'
)
_SPOILER_INLINE = _SPOILER_WARNING + '<span class="spoilertext" style="display: none">{text}</span>'
_SPOILER_BLOCK = _SPOILER_WARNING + '<div class="spoilertext" style="display: none">'


# ---------------------------------------------------------------------------
# URL auto-linking (Moebooru ``parseurl`` semantics, linear-time scanner)
# ---------------------------------------------------------------------------
#
# Moebooru's four link regexes contain groups of the form
# ``(?:(?!&gt;&gt;).)+``. Each iteration consumes exactly one character, so
# the groups themselves can't backtrack exponentially — but a crafted body
# such as a long run of repeated ``&lt;&lt;http://`` prefixes with no
# ``&gt;&gt;`` terminator makes the engine re-scan the whole tail once per
# prefix: ~0.9 s for 40 KB, minutes for a 1 MB comment (measured). Every
# view of that comment/wiki page re-pays it, so it is a stored CPU-DoS.
#
# The scanner below reproduces the regexes' match sets byte-for-byte (the
# test suite fuzzes old vs new against each other) but each pass is O(n):
# candidate discovery and runs are C-level (str.find / one regex per run),
# and the ``&gt;&gt;`` terminator pointer only ever advances.
#
# Only h?ttps?:// schemes ever match, so no data:/vbscript:/javascript:
# anchor can be produced. youjo modernization over Moebooru: anchors get
# rel="nofollow noopener noreferrer" (spam + tabnabbing hygiene).

_LT = "&lt;"
_GT = "&gt;"
_QUOTE = "&quot;"
_BARE_SCHEME = re.compile(r"h?ttps?://")
#: maximal run of URL-body characters (no whitespace, no <, >, ", ')
_URL_RUN = re.compile(r"[^\s<>\"']*")
#: characters that must never appear unescaped inside an href="..." attribute
_BAD_HREF_RE = re.compile(r"[\s<>\"']")


def _advance_tag_state(
    s: str, cur: int, target: int, in_tag: bool
) -> tuple[int, bool]:
    """Advance a linear-time `<` / `>` cursor to ``target``, reporting
    whether ``target`` lies inside an already-emitted HTML tag."""
    while cur < target:
        ch = ">" if in_tag else "<"
        nxt = s.find(ch, cur, target)
        if nxt == -1:
            return target, in_tag
        in_tag = not in_tag
        cur = nxt + 1
    return target, in_tag


def _scheme_len(s: str, i: int) -> int:
    """Length of the typo-tolerant ``h?ttps?://`` scheme at ``i`` (0 if none).

    Exactly one variant matches at a position (they are mutually exclusive
    prefixes), mirroring the regex's greedy ``h?``/``s?``."""
    if s.startswith("https://", i):
        return 8
    if s.startswith("http://", i):
        return 7
    if s.startswith("ttps://", i):
        return 7
    if s.startswith("ttp://", i):
        return 6
    return 0


def _pass_bare(s: str, rel: str) -> str:
    """Pass 1 — bare URLs: ``(^|\\s|\\(|>)h?ttps?://run`` where the run
    stops at whitespace/``<``/``>``/``"``/``'``/``&gt;&gt;`` and the URL ends
    at the last position holding a non-`.` character (a trailing ``&`` of
    ``&gt;&gt;`` counts — regex parity)."""
    out: list[str] = []
    last = 0
    pos = 0
    n = len(s)
    tag_cur = 0
    in_tag = False
    while pos < n:
        m = _BARE_SCHEME.search(s, pos)
        if m is None:
            break
        start = m.start()
        tag_cur, in_tag = _advance_tag_state(s, tag_cur, start, in_tag)
        if in_tag:
            pos = start + 1
            continue
        if start > 0 and not (s[start - 1].isspace() or s[start - 1] in "(>"):
            pos = start + 1
            continue
        end = m.end()
        # maximal [^\s<>"'] run from the scheme end, truncated at &gt;&gt;
        run_end = _URL_RUN.match(s, end).end()
        gt = s.find(_GT + _GT, end, run_end)
        j = gt if gt != -1 else run_end
        if j < n and s[j] == "&":
            p = j  # URL ends on the & of &gt;&gt; (the regex allows it)
        else:
            p = j - 1
            while p >= end + 1 and s[p] == ".":
                p -= 1
        if p < end + 1:  # need scheme + >=1 run char + final char
            pos = start + 1
            continue
        url = s[start:p + 1]
        out.append(s[last:start])
        out.append(f'<a href="{url}"{rel}>{url}</a>')
        last = pos = p + 1
    out.append(s[last:])
    return "".join(out)


def _pass_angle(s: str, rel: str, labeled: bool) -> str:
    """Passes 2/3 — ``<<url|label>>`` / ``<<url>>``.

    The url runs from the scheme to the FIRST ``&gt;&gt;`` (the group can't
    cross it) and may not cross a newline (``.`` has no DOTALL); for the
    labeled form the split is the LAST ``|`` before it (greedy url group).
    The ``&gt;&gt;`` terminator and newline pointers only ever advance,
    because candidates are processed left to right.

    Security invariant: candidates inside existing HTML tags or whose
    extracted URL contains whitespace or raw ``<``, ``>``, ``"``, ``'``
    (e.g. HTML emitted by an earlier pass) are rejected so a generated
    ``href="..."`` can never break out of its attribute."""
    out: list[str] = []
    last = 0
    pos = 0
    n = len(s)
    gtgt = _GT + _GT
    t = s.find(gtgt, 0)
    if t == -1:
        return s
    line_end = -1
    tag_cur = 0
    in_tag = False
    bad_m = _BAD_HREF_RE.search(s, 0)
    bad_pos = bad_m.start() if bad_m is not None else n
    pipe_for_t = -1
    pipe_val = -1
    while True:
        q = s.find(_LT + _LT, pos)
        if q == -1:
            break
        tag_cur, in_tag = _advance_tag_state(s, tag_cur, q, in_tag)
        if in_tag:
            pos = q + 1
            continue
        scheme_start = q + 8  # len("&lt;&lt;")
        slen = _scheme_len(s, scheme_start)
        if slen == 0:
            pos = q + 1
            continue
        scheme_end = scheme_start + slen
        while t != -1 and t < scheme_end:
            t = s.find(gtgt, t + 8)  # len("&gt;&gt;")
        if t == -1:
            break
        if line_end < scheme_end:
            le = s.find("\n", scheme_end)
            line_end = n if le == -1 else le
        if t < scheme_end + 1 or t >= line_end:
            pos = q + 1
            continue
        if labeled:
            # group 1 = scheme + >=1 char, so the pipe can't sit right
            # after the scheme (regex parity); the label needs >=1 char.
            if pipe_for_t != t:
                pipe_val = s.rfind("|", 0, t - 1)
                pipe_for_t = t
            split = pipe_val if pipe_val >= scheme_end + 1 else -1
            if split == -1:
                pos = q + 1
                continue
            url_end = split
        else:
            url_end = t
        if bad_pos < scheme_start:
            bad_m = _BAD_HREF_RE.search(s, scheme_start)
            bad_pos = bad_m.start() if bad_m is not None else n
        if bad_pos < url_end:
            pos = q + 1
            continue
        url = s[scheme_start:url_end]
        label = s[url_end + 1:t] if labeled else url
        out.append(s[last:q])
        out.append(f'<a href="{url}"{rel}>{label}</a>')
        last = pos = t + 8  # len("&gt;&gt;")
    out.append(s[last:])
    return "".join(out)


def _pass_quoted(s: str, rel: str) -> str:
    """Pass 4 — ``(^|\\s|>)&quot;label&quot;:url``. The label runs to the
    first following ``&quot;`` (the group can't cross it) on the same line
    (``.`` has no DOTALL), which must be followed by ``:``; the url is
    scheme + maximal [^\\s<>"'] run ending at the last non-`.` position."""
    out: list[str] = []
    last = 0
    pos = 0
    n = len(s)
    line_end = -1
    tag_cur = 0
    in_tag = False
    while pos < n:
        q = s.find(_QUOTE, pos)
        if q == -1:
            break
        tag_cur, in_tag = _advance_tag_state(s, tag_cur, q, in_tag)
        if in_tag:
            pos = q + 1
            continue
        if q > 0 and not (s[q - 1].isspace() or s[q - 1] == ">"):
            pos = q + 1
            continue
        if line_end < q + 6:
            le = s.find("\n", q + 6)
            line_end = n if le == -1 else le
        q2 = s.find(_QUOTE, q + 6, line_end)
        if q2 == -1 or q2 == q + 6:  # label must be non-empty (same line)
            pos = q + 1
            continue
        if s[q2 + 6:q2 + 7] != ":":
            pos = q + 1
            continue
        ustart = q2 + 7
        slen = _scheme_len(s, ustart)
        if slen == 0:
            pos = q + 1
            continue
        uend = ustart + slen
        j = _URL_RUN.match(s, uend).end()
        p = j - 1
        while p >= uend + 1 and s[p] == ".":
            p -= 1
        if p < uend + 1:
            pos = q + 1
            continue
        url = s[ustart:p + 1]
        label = s[q + 6:q2]
        out.append(s[last:q])
        out.append(f'<a href="{url}"{rel}>{label}</a>')
        last = pos = p + 1
    out.append(s[last:])
    return "".join(out)


def _parse_url(s: str) -> str:
    # Runs on escaped text, so "<" appears as "&lt;" and the "not a link"
    # guard looks for the escaped ">>". The four passes run sequentially
    # exactly like the original re.sub chain.
    rel = ' rel="nofollow noopener noreferrer"'
    s = _pass_bare(s, rel)
    s = _pass_angle(s, rel, labeled=True)
    s = _pass_angle(s, rel, labeled=False)
    s = _pass_quoted(s, rel)
    # Fix ttp/ttps scheme typos introduced above.
    return s.replace('<a href="ttp', '<a href="http')


def _sub_inline_pairs(s: str, openers, closers, transform) -> str:
    """Linear-time, same-line ``opener(inner)closer`` rewrite — the
    find-based twin of
    ``re.sub(re.escape(opener) + r"(.+?)" + re.escape(closer), ...)``.

    The regex form re-scans from every failing opener position: a body
    full of unclosed openers (80 KB of ``"[[``) cost ~17 s (O(n²)), and
    the body is attacker-controlled and STORED (wiki/forum), so every
    later render paid it again. This scanner is linear — closer
    positions are collected in one pass and both pointers only move
    forward. Semantics match the unflagged ``(.+?)`` regex exactly:
    the inner must be non-empty and must not cross a newline; an opener
    with no same-line closer stays literal text. ``openers``/``closers``
    may be one literal each or a tuple of alternates (the regex
    alternation matched whichever literal fits at the leftmost
    position). ``transform(inner)`` builds the replacement per pair."""
    openers = (openers,) if isinstance(openers, str) else tuple(openers)
    close_lits = (closers,) if isinstance(closers, str) else tuple(closers)
    if not any(o in s for o in openers):
        return s
    n = len(s)
    close_pos: list[tuple[int, int]] = []  # (offset, literal length)
    for lit in close_lits:
        j = s.find(lit)
        while j != -1:
            close_pos.append((j, len(lit)))
            j = s.find(lit, j + 1)
    close_pos.sort()

    # Monotonic per-opener cursors: once an opener returns -1 it stays at `n`
    # and is never re-scanned, preventing O(n^2) on unbalanced alternates.
    next_pos = [p if p != -1 else n for p in (s.find(o, 0) for o in openers)]

    def _next_opener(start: int) -> tuple[int, str]:
        best = n
        best_o = ""
        for idx, o in enumerate(openers):
            p = next_pos[idx]
            if p < start:
                p = s.find(o, start)
                if p == -1:
                    p = n
                next_pos[idx] = p
            if p < best:
                best = p
                best_o = o
        return (-1, "") if best == n else (best, best_o)

    out: list[str] = []
    last = 0
    line_end = -1
    i, prefix = _next_opener(0)
    k = 0
    while i != -1:
        end = i + len(prefix)
        if line_end < end:
            le = s.find("\n", end)
            line_end = n if le == -1 else le
        while k < len(close_pos) and close_pos[k][0] <= end:
            k += 1
        if k < len(close_pos) and close_pos[k][0] < line_end:
            j, clen = close_pos[k]
            out.append(s[last:i])
            out.append(transform(s[end:j]))
            last = j + clen
            k += 1
            i, prefix = _next_opener(last)
        else:
            out.append(s[last:i + 1])
            last = i + 1
            i, prefix = _next_opener(last)
    out.append(s[last:])
    return "".join(out)


def _sub_labeled_spoiler_inline(s: str, transform) -> str:
    """Linear-time, same-line twin of
    ``re.sub(r"\\[spoilers?=(.+?)\\](.+?)\\[\\/spoilers?\\]", ...)``:
    ``[spoiler=label]body[/spoiler]`` with non-empty label and body that
    must not cross a newline (unflagged ``.+?``). The opener is the
    ``[spoiler=``/``[spoilers=`` alternate, the body closer the
    ``[/spoiler]``/``[/spoilers]`` alternate (whichever comes first).
    ``transform(label, body)`` builds the replacement."""
    if "[spoiler" not in s:
        return s
    n = len(s)
    brackets: list[int] = []
    q = s.find("]")
    while q != -1:
        brackets.append(q)
        q = s.find("]", q + 1)
    close_pos: list[tuple[int, int]] = []
    for lit in ("[/spoiler]", "[/spoilers]"):
        j = s.find(lit)
        while j != -1:
            close_pos.append((j, len(lit)))
            j = s.find(lit, j + 1)
    close_pos.sort()

    spoiler_openers = ("[spoiler=", "[spoilers=")
    next_pos = [p if p != -1 else n for p in (s.find(o, 0) for o in spoiler_openers)]

    def _next_opener(start: int) -> int:
        best = n
        for idx, o in enumerate(spoiler_openers):
            p = next_pos[idx]
            if p < start:
                p = s.find(o, start)
                if p == -1:
                    p = n
                next_pos[idx] = p
            if p < best:
                best = p
        return -1 if best == n else best

    out: list[str] = []
    last = 0
    line_end = -1
    i = _next_opener(0)
    kb = 0
    kc = 0
    while i != -1:
        prefix_len = 10 if s[i:i + 10] == "[spoilers=" else 9
        after = i + prefix_len
        if line_end < after:
            le = s.find("\n", after)
            line_end = n if le == -1 else le
        while kb < len(brackets) and brackets[kb] <= after:
            kb += 1
        if kb >= len(brackets) or brackets[kb] >= line_end:
            out.append(s[last:i + 1])
            last = i + 1
            i = _next_opener(last)
            continue
        label_end = brackets[kb]
        while kc < len(close_pos) and close_pos[kc][0] <= label_end:
            kc += 1
        if kc >= len(close_pos) or close_pos[kc][0] >= line_end:
            out.append(s[last:i + 1])
            last = i + 1
            i = _next_opener(last)
            continue
        cpos, clen = close_pos[kc]
        out.append(s[last:i])
        out.append(transform(s[after:label_end], s[label_end + 1:cpos]))
        last = cpos + clen
        kc += 1
        i = _next_opener(last)
    out.append(s[last:])
    return "".join(out)


def _parse_inline(s: str) -> str:
    # Wiki + post-search links. The pair rewrites use the linear
    # scanners (the ``(.+?)`` regex forms are O(n²) on bodies full of
    # unclosed openers — an anonymous, and once stored a permanent, CPU
    # DoS; see _sub_inline_pairs).
    s = _sub_inline_pairs(s, "[[", "]]", _wiki_link)
    s = _sub_inline_pairs(s, "{{", "}}", _tags_link)

    # Emphasis + post/comment/forum/pool references.
    s = _sub_inline_pairs(s, "[b]", "[/b]",
                          lambda inner: f"<strong>{inner}</strong>")
    s = _sub_inline_pairs(s, "[i]", "[/i]", lambda inner: f"<em>{inner}</em>")
    s = re.sub(r"(post #(\d+))", _post_link, s, flags=re.I)
    s = re.sub(r"(comment #(\d+))", _comment_link, s, flags=re.I)
    s = re.sub(r"(forum #(\d+))", _forum_link, s, flags=re.I)
    s = re.sub(r"(pool #(\d+))", _pool_link, s, flags=re.I)

    # Single-line spoilers first (a spoiler body can't span newlines — the
    # old non-greedy ``(.+?)`` regexes matched that way by accident), then
    # the open/close block forms for whatever remains. All pair rewrites go
    # through the linear scanners below: the ``(.+?)`` regex forms are
    # O(n²) on bodies full of unclosed openers.
    s = _sub_inline_pairs(
        s,
        ("[spoiler]", "[spoilers]"),
        ("[/spoiler]", "[/spoilers]"),
        lambda inner: _SPOILER_INLINE.format(label="spoiler", text=inner),
    )
    s = _sub_labeled_spoiler_inline(
        s,
        lambda label, body: _SPOILER_INLINE.format(label=label, text=body),
    )
    s = s.replace("[spoiler]", _SPOILER_BLOCK.format(label="spoiler"))
    s = s.replace("[spoilers]", _SPOILER_BLOCK.format(label="spoiler"))
    s = _sub_inline_pairs(
        s,
        ("[spoiler=", "[spoilers="),
        "]",
        lambda label: _SPOILER_BLOCK.format(label=label),
    )
    s = s.replace("[/spoiler]", "</div>")
    s = s.replace("[/spoilers]", "</div>")

    # Quotes (no author label in DText).
    s = s.replace("[quote]", "<blockquote><div>")
    s = s.replace("[/quote]", "</div></blockquote>")

    s = _parse_url(s)

    # Drop newlines that would break block structure, then LF → <br>.
    s = re.sub(r"\n+(</div>)", r"\1", s)
    s = re.sub(r"(</(ul|h\d+|blockquote)>)\n+", r"\1", s)
    s = re.sub(r"(<blockquote><div>)\n+", r"\1", s)
    return s.replace("\n", "<br>")


#: The only ``<div>``/``</div>``/``<blockquote>`` a DText body can produce
#: are these four tokens (quote + block-spoiler open/close; inline spoilers
#: use ``<span>``). They anchor the balance scan below.
_QUOTE_OPEN = "<blockquote><div>"
_QUOTE_CLOSE = "</div></blockquote>"
_SPOILER_OPEN = '<div class="spoilertext" style="display: none">'

#: One alternation per structural token; the quote close must precede the
#: bare ``</div>`` (it embeds one).
_STRUCT_TOKEN_RE = re.compile(
    re.escape(_QUOTE_OPEN)
    + "|"
    + re.escape(_QUOTE_CLOSE)
    + "|"
    + re.escape(_SPOILER_OPEN)
    + "|</div>"
)


def _drop_stray_closers(s: str) -> tuple[str, list[str]]:
    """Drop quote/spoiler closers that have no matching open block and
    return ``(cleaned_html, open_stack)`` in innermost-last order."""
    stack: list[str] = []  # "q" / "s" per open block, innermost last

    def _sub(m: re.Match) -> str:
        tok = m.group(0)
        if tok == _QUOTE_OPEN:
            stack.append("q")
            return tok
        if tok == _SPOILER_OPEN:
            stack.append("s")
            return tok
        # A closer: kept only against the innermost open block (LIFO).
        kind = "q" if tok == _QUOTE_CLOSE else "s"
        if stack and stack[-1] == kind:
            stack.pop()
            return tok
        return ""  # stray or mismatched closer → drop

    return _STRUCT_TOKEN_RE.sub(_sub, s), stack


def _balance_blocks(s: str) -> str:
    """Close any quote/spoiler blocks the author left open in strict LIFO
    nesting order, after dropping stray closers."""
    s, stack = _drop_stray_closers(s)
    if stack:
        closers = [_QUOTE_CLOSE if kind == "q" else "</div>" for kind in reversed(stack)]
        s += "".join(closers)
    return s


# ---------------------------------------------------------------------------
# public API
# ---------------------------------------------------------------------------

def dtext_parse(text: str | None) -> str:
    """Parse a DText body into HTML. Safe to embed as-is: the input is
    fully escaped before any substitution runs."""
    if not text:
        return ""
    s = text.strip()
    s = re.sub(r"\r\n?", "\n", s)
    s = re.sub(r"\n{3,}", "\n\n", s)
    s = html.escape(s, quote=True)
    s = re.sub(r" *\n *", "\n", s)

    s = _parse_lines(s)
    s = _parse_inline(s)
    return _balance_blocks(s)
