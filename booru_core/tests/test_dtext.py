"""
DText contract tests.

The 12 cases under ``moebooru/test/models/dtext/tests`` are ported verbatim
(whitespace-normalized comparison, same as Moebooru's test helper) with
youjo link schemes substituted:
  /wiki/show?title= → /wiki/?title=
  /post?tags=       → /?tags=
  /post/show/N      → /post/N/
  /comment/show/N   → /comment/N/
  /forum/show/N     → /forum/N/
  /pool/show/N      → /pool/N/
and ``&`` stays entity-escaped inside generated hrefs (Nokogiri's
re-serialization in the original emitted a bare ``&``).
"""
from __future__ import annotations

import re

import pytest

from booru_core.dtext import dtext_parse


def norm(html: str) -> str:
    """Comparison normalizer: collapse whitespace *between* tags (the
    whitespace Nokogiri's pretty-printing adds in Moebooru) while leaving
    text content and attribute values intact."""
    html = re.sub(r">\s+<", "><", html)
    return html.strip()


CASES = [
    # ------------------------------------------------------------------ #
    ("another-external-links",
     "ttp://test\n"
     "https://192.123.123/?q=test&/#!test\n"
     "http://test-test.net\n"
     "ttps://fudanchii.net\n"
     "http://yande.re/",
     '<a href="http://test" rel="nofollow noopener noreferrer">ttp://test</a><br>'
     '<a href="https://192.123.123/?q=test&amp;/#!test" rel="nofollow noopener noreferrer">'
     "https://192.123.123/?q=test&amp;/#!test</a><br>"
     '<a href="http://test-test.net" rel="nofollow noopener noreferrer">http://test-test.net</a><br>'
     '<a href="https://fudanchii.net" rel="nofollow noopener noreferrer">ttps://fudanchii.net</a><br>'
     '<a href="http://yande.re/" rel="nofollow noopener noreferrer">http://yande.re/</a>'),

    ("header",
     "h1. hello\nthere\nh2. hello there",
     "<h1>hello</h1>there<br><h2>hello there</h2>"),

    ("line-list",
     "This is a line.\n* List 1\n* List 2\n* List 3\n"
     "Back to line.\n Another line.\n* Item 1\n* Item 2\n"
     "h2. Header 2\nNot a list or header.",
     "This is a line.<br>"
     "<ul><li>List 1</li><li>List 2</li><li>List 3</li></ul>"
     "Back to line.<br>Another line.<br>"
     "<ul><li>Item 1</li><li>Item 2</li></ul>"
     "<h2>Header 2</h2>Not a list or header."),

    ("links",
     "link to wiki [[5 nen me no houkago]]\n"
     "another link [[5 nen me no houkago|kantoku]]\n"
     "search tag {{kantoku yuuhi}}\n"
     "Post #2 Pool #3, (comment #2): forum #15.\n"
     "\n"
     "test <<http://yande.re/>><<http://yande.re/post>>"
     "<<http://yande.re>><<http://yande.re/post>>"
     "<<http://yande.re|yande.re>><<http://yande.re|yande.re>>\n"
     "\n"
     "<<https://yande.re/|Aurelia>><<https://yande.re/|syaoran>>\n"
     "<<https://yande.re/|Aurelia>>a<<https://yande.re/|syaoran>>\n"
     "<<https://yande.re/|Aurelia>>/<<https://yande.re/|syaoran>>\n"
     "<<https://yande.re/|Aurelia>> <<https://yande.re/|syaoran>>",
     'link to wiki <a href="/wiki/?title=5_nen_me_no_houkago">5 nen me no houkago</a><br>'
     'another link <a href="/wiki/?title=5_nen_me_no_houkago">kantoku</a><br>'
     'search tag <a href="/?tags=kantoku%20yuuhi">kantoku yuuhi</a><br>'
     '<a href="/post/2/">Post #2</a> '
     '<a href="/pool/3/">Pool #3</a>, '
     '(<a href="/comment/2/">comment #2</a>): '
     '<a href="/forum/15/">forum #15</a>.<br><br>'
     "test <a href=\"http://yande.re/\" rel=\"nofollow noopener noreferrer\">http://yande.re/</a> "
     "<a href=\"http://yande.re/post\" rel=\"nofollow noopener noreferrer\">http://yande.re/post</a> "
     "<a href=\"http://yande.re\" rel=\"nofollow noopener noreferrer\">http://yande.re</a>"
     "<a href=\"http://yande.re/post\" rel=\"nofollow noopener noreferrer\">http://yande.re/post</a> "
     "<a href=\"http://yande.re\" rel=\"nofollow noopener noreferrer\">yande.re</a> "
     "<a href=\"http://yande.re\" rel=\"nofollow noopener noreferrer\">yande.re</a><br><br>"
     '<a href="https://yande.re/" rel="nofollow noopener noreferrer">Aurelia</a><a href="https://yande.re/" rel="nofollow noopener noreferrer">syaoran</a><br>'
     '<a href="https://yande.re/" rel="nofollow noopener noreferrer">Aurelia</a>a<a href="https://yande.re/" rel="nofollow noopener noreferrer">syaoran</a><br>'
     '<a href="https://yande.re/" rel="nofollow noopener noreferrer">Aurelia</a>/<a href="https://yande.re/" rel="nofollow noopener noreferrer">syaoran</a><br>'
     '<a href="https://yande.re/" rel="nofollow noopener noreferrer">Aurelia</a> <a href="https://yande.re/" rel="nofollow noopener noreferrer">syaoran</a>'),

    ("list",
     "h2. lololol\n* nyahahaha\nwahahaha\n\n* nyaha\n** nyahaha\nwahaha",
     "<h2>lololol</h2>"
     "<ul><li>nyahahaha</li></ul>"
     "wahahaha<br><br>"
     "<ul><li>nyaha<ul><li>nyahaha</li></ul></li></ul>"
     "wahaha"),

    ("list2",
     "* abcd\n** abcd\n* abcd\n** abcd\nlololol",
     "<ul><li>abcd<ul><li>abcd</li></ul></li>"
     "<li>abcd<ul><li>abcd</li></ul></li></ul>"
     "lololol"),

    ("list3",
     "* 1\ntest** this is not a list\n2**\n* 3\nh4.*4* \n* a\n* b\n"
     "It's*NOT*supposed to look like this!!!\n\n"
     "There should not be any nested lists or indented lines...\n"
     "* x\n\n* y\n\n* z",
     "<ul><li>1</li></ul>"
     "test** this is not a list<br>2**<br>"
     "<ul><li>3</li></ul>"
     "<h4>*4*</h4>"
     "<ul><li>a</li><li>b</li></ul>"
     "It&#x27;s*NOT*supposed to look like this!!!<br><br>"
     "There should not be any nested lists or indented lines...<br>"
     "<ul><li>x</li></ul><ul><li>y</li></ul><ul><li>z</li></ul>"),

    ("list-and-link",
     "* http://www.google.com",
     '<ul><li><a href="http://www.google.com" rel="nofollow noopener noreferrer">http://www.google.com</a></li></ul>'),

    ("composite-1",
     "h1. header\n\n"
     "A paragraph, notice the\nblank line between each tags?\n\n"
     "h3. another header\n"
     "[spoiler]\nI have spoiler\n[/spoiler]\n"
     "[spoilers]morespoiler[/spoilers]\n"
     "[spoiler=is this a spoiler?]spoilersssss[/spoilers]\n"
     "[spoilers=guess what is this] a\nspoilers\n[/spoiler]\n\n"
     "h2. list a-list\n"
     "* list\n** nested\n* list\n** nested\n*** more nested?\n"
     "this will inherit the last nested list\n* list",
     "<h1>header</h1>"
     "A paragraph, notice the<br>blank line between each tags?<br><br>"
     "<h3>another header</h3>"
     '<span class="spoiler js-comment--spoiler">'
     '<span class="spoilerwarning">spoiler</span></span>'
     '<div class="spoilertext" style="display: none"><br>I have spoiler</div><br>'
     '<span class="spoiler js-comment--spoiler">'
     '<span class="spoilerwarning">spoiler</span></span>'
     '<span class="spoilertext" style="display: none">morespoiler</span><br>'
     '<span class="spoiler js-comment--spoiler">'
     '<span class="spoilerwarning">is this a spoiler?</span></span>'
     '<span class="spoilertext" style="display: none">spoilersssss</span><br>'
     '<span class="spoiler js-comment--spoiler">'
     '<span class="spoilerwarning">guess what is this</span></span>'
     '<div class="spoilertext" style="display: none"> a<br>spoilers</div><br><br>'
     "<h2>list a-list</h2>"
     "<ul><li>list<ul><li>nested</li></ul></li>"
     "<li>list<ul><li>nested<ul><li>more nested?</li></ul></li></ul></li></ul>"
     "this will inherit the last nested list<br>"
     "<ul><li>list</li></ul>"),

    ("composite-2",
     "h1. header\n"
     "A paragraph, notice the\nblank line between each tags?\n\n"
     "h3. another header\n"
     "[spoiler]\nI have spoiler\n[/spoiler]\n"
     "[spoilers]morespoiler[/spoilers]\n"
     "[spoiler=is this a spoiler?]spoilersssss[/spoilers]\n"
     "[spoilers=guess what is this] a\nspoilers\n[/spoiler]\n\n"
     "h2. list a-list\n"
     "* list\n** [b]nested[/b]\n* [b]list[/b]\n** [i]nested[/i]\n*** [i]more nested?[/i]\n"
     "this will inherit the last nested list\n* list",
     "<h1>header</h1>"
     "A paragraph, notice the<br>blank line between each tags?<br><br>"
     "<h3>another header</h3>"
     '<span class="spoiler js-comment--spoiler">'
     '<span class="spoilerwarning">spoiler</span></span>'
     '<div class="spoilertext" style="display: none"><br>I have spoiler</div><br>'
     '<span class="spoiler js-comment--spoiler">'
     '<span class="spoilerwarning">spoiler</span></span>'
     '<span class="spoilertext" style="display: none">morespoiler</span><br>'
     '<span class="spoiler js-comment--spoiler">'
     '<span class="spoilerwarning">is this a spoiler?</span></span>'
     '<span class="spoilertext" style="display: none">spoilersssss</span><br>'
     '<span class="spoiler js-comment--spoiler">'
     '<span class="spoilerwarning">guess what is this</span></span>'
     '<div class="spoilertext" style="display: none"> a<br>spoilers</div><br><br>'
     "<h2>list a-list</h2>"
     "<ul><li>list<ul><li><strong>nested</strong></li></ul></li>"
     "<li><strong>list</strong><ul><li><em>nested</em>"
     "<ul><li><em>more nested?</em></li></ul></li></ul></li></ul>"
     "this will inherit the last nested list<br>"
     "<ul><li>list</li></ul>"),

    ("external-link",
     'So this is the link to the <<ttps://bitbucket.org/edogawaconan/moebooru/wiki/DText|wiki>> '
     'also test if two "links":http://translate.google.com/#ja|en|にゃ will work in one line\n'
     'in the next line lets put "this link":http://www.google.co.id/#hl=id&gs_nf=1&cp=20'
     '&gs_id=3c&xhr=t&q=puppet,+chef,+salt,&pf=p&output=search&sclient=psy-ab'
     '&oq=puppet,+chef,+salt,+&aq=f&aqi=&aql=&gs_l=&pbx=1&bav=on.2,or.r_gc.r_pw.r_qf.,cf.osb'
     '&fp=47876603bef70883&biw=1366&bih=654 sample of bad link.\n'
     "And for the last here is the good one http://fudanchii.net.\n"
     "https://192.168.0.131\n"
     "http://localhost http://[1080:0:0:0:8:800:200C:417A]/index.html\n"
     "<<https://yande.re/test/aloha>> <<this is | not a link>>\n"
     "ttp://127.0.0.1/welp ttps://127.0.0.1/welp\n"
     "http://[3ffe:2a00:100:7031::1]\n"
     "ttp://[::192.9.5.5]/ipng",
     "So this is the link to the "
     '<a href="https://bitbucket.org/edogawaconan/moebooru/wiki/DText" rel="nofollow noopener noreferrer">wiki</a> '
     'also test if two <a href="http://translate.google.com/#ja|en|にゃ" rel="nofollow noopener noreferrer">links</a> '
     "will work in one line<br>"
     'in the next line lets put <a href="http://www.google.co.id/#hl=id&amp;gs_nf=1'
     '&amp;cp=20&amp;gs_id=3c&amp;xhr=t&amp;q=puppet,+chef,+salt,&amp;pf=p&amp;output=search'
     '&amp;sclient=psy-ab&amp;oq=puppet,+chef,+salt,+&amp;aq=f&amp;aqi=&amp;aql=&amp;gs_l='
     '&amp;pbx=1&amp;bav=on.2,or.r_gc.r_pw.r_qf.,cf.osb&amp;fp=47876603bef70883'
     '&amp;biw=1366&amp;bih=654" rel="nofollow noopener noreferrer">this link</a> sample of bad link.<br>'
     'And for the last here is the good one <a href="http://fudanchii.net" rel="nofollow noopener noreferrer">'
     "http://fudanchii.net</a>.<br>"
     '<a href="https://192.168.0.131" rel="nofollow noopener noreferrer">https://192.168.0.131</a><br>'
     '<a href="http://localhost" rel="nofollow noopener noreferrer">http://localhost</a> '
     '<a href="http://[1080:0:0:0:8:800:200C:417A]/index.html" rel="nofollow noopener noreferrer">'
     "http://[1080:0:0:0:8:800:200C:417A]/index.html</a><br>"
     '<a href="https://yande.re/test/aloha" rel="nofollow noopener noreferrer">https://yande.re/test/aloha</a> '
     "&lt;&lt;this is | not a link&gt;&gt;<br>"
     '<a href="http://127.0.0.1/welp" rel="nofollow noopener noreferrer">ttp://127.0.0.1/welp</a> '
     '<a href="https://127.0.0.1/welp" rel="nofollow noopener noreferrer">ttps://127.0.0.1/welp</a><br>'
     '<a href="http://[3ffe:2a00:100:7031::1]" rel="nofollow noopener noreferrer">http://[3ffe:2a00:100:7031::1]</a><br>'
     '<a href="http://[::192.9.5.5]/ipng" rel="nofollow noopener noreferrer">ttp://[::192.9.5.5]/ipng</a>'),

    ("link-injection",
     "<<javascript:alert(1);http://test.com|pwned>>\n"
     "<<javascript:alert(1);/*\nhttp://fudanchii.net\n*/|lol>>\n"
     '"lol":javascript:alert(1);http://nyahahaha.com\n'
     "<<http://fudanchii.net|my site>>\n"
     "<<javascript:alert(1);http://fudanchii.net>>\n"
     "javascript:alert(1);/*\nhttp://fudanchii.net\n*/",
     "&lt;&lt;javascript:alert(1);http://test.com|pwned&gt;&gt;<br>"
     "&lt;&lt;javascript:alert(1);/*<br>"
     '<a href="http://fudanchii.net" rel="nofollow noopener noreferrer">http://fudanchii.net</a><br>'
     "*/|lol&gt;&gt;<br>"
     "&quot;lol&quot;:javascript:alert(1);http://nyahahaha.com<br>"
     '<a href="http://fudanchii.net" rel="nofollow noopener noreferrer">my site</a><br>'
     "&lt;&lt;javascript:alert(1);http://fudanchii.net&gt;&gt;<br>"
     "javascript:alert(1);/*<br>"
     '<a href="http://fudanchii.net" rel="nofollow noopener noreferrer">http://fudanchii.net</a><br>'
     "*/"),
]


@pytest.mark.parametrize("name, source, expected", CASES, ids=[c[0] for c in CASES])
def test_dtext_golden_cases(name, source, expected):
    assert norm(dtext_parse(source)) == norm(expected)


# ---------------------------------------------------------------------------
# markup basics + safety
# ---------------------------------------------------------------------------

def test_emphasis():
    assert norm(dtext_parse("[b]bold[/b] and [i]italic[/i]")) == norm(
        "<strong>bold</strong> and <em>italic</em>"
    )


def test_quote_block():
    assert norm(dtext_parse("[quote]\nline one\nline two\n[/quote]")) == norm(
        "<blockquote><div>line one<br>line two</div></blockquote>"
    )


def test_quote_in_line():
    out = dtext_parse('said [quote]hello[/quote] after')
    assert norm(out) == norm("said <blockquote><div>hello</div></blockquote> after")


def test_unclosed_blocks_are_balanced():
    out = dtext_parse("[quote]dangling")
    assert out.count("<blockquote><div>") == out.count("</div></blockquote>")
    out = dtext_parse("[spoiler]dangling")
    assert out.count('<div class="spoilertext" style="display: none">') == \
        out.count("</div>")


def test_stray_closers_are_dropped_not_injected():
    """A ``[/quote]``/``[/spoiler]`` with no matching opener must not emit
    raw ``</div></blockquote>`` / ``</div>`` — that would unbalance the
    surrounding page DOM. Stray closers are dropped; well-formed bodies
    are untouched."""
    # lone stray closers -> no raw structural HTML at all
    for token in ("[/quote]", "[/spoiler]"):
        out = dtext_parse(token)
        assert "</" not in out, (token, out)

    # stray closer between text -> dropped, text preserved
    out = dtext_parse("before [/quote] after")
    assert "</" not in out
    assert norm(out) == "before  after"
    out = dtext_parse("x [/spoiler]")
    assert "</div>" not in out

    # stray closer BEFORE a real block: dropped, the real block stays
    # balanced (balance-first ordering would leave this unclosed)
    out = dtext_parse("[/quote] [quote]x[/quote]")
    assert out.count("<blockquote><div>") == 1
    assert out.count("</div></blockquote>") == 1
    assert norm(out) == "<blockquote><div>x</div></blockquote>"

    # several strays plus one real (multi-line) spoiler block
    out = dtext_parse("[/quote][/quote] [spoiler]\ns[/spoiler]")
    assert out.count("<blockquote><div>") == 0
    assert out.count("</div></blockquote>") == 0
    assert out.count('<div class="spoilertext" style="display: none">') == 1
    assert out.count("</div>") == 1


def test_empty_and_none():
    assert dtext_parse("") == ""
    assert dtext_parse(None) == ""
    assert dtext_parse("   \n  ") == ""


def test_html_is_escaped_not_injected():
    out = dtext_parse("<script>alert(1)</script> and <b>raw</b>")
    assert "<script>" not in out
    assert "&lt;script&gt;" in out
    assert "<b>" not in out  # raw <b> is markup, not DText


def test_no_javascript_href():
    out = dtext_parse('<<javascript:alert(1)|click>>')
    assert 'href="javascript:' not in out
    assert "&lt;&lt;javascript:alert(1)|click&gt;&gt;" in norm(out)


def test_attribute_injection_is_escaped():
    # a real (unescaped) attribute would contain a literal quote after the =
    out = dtext_parse('[b]" onmouseover="x[/b]')
    assert ' onmouseover="' not in out
    assert ' onmouseover=&quot;' in out


def test_line_break_normalization():
    assert dtext_parse("a\r\nb\rc\nd") == "a<br>b<br>c<br>d"


def test_three_newlines_collapse():
    out = dtext_parse("a\n\n\n\nb")
    assert out == "a<br><br>b"


# ---------------------------------------------------------------------------
# URL-linker equivalence fuzz: the current scanner vs the legacy regex
# implementation (Moebooru's parseurl, byte-for-byte). The regexes are
# worst-case quadratic on crafted input, so the fuzz runs on short strings
# only — see the timing regression test below for the DoS case.
# ---------------------------------------------------------------------------

from booru_core.dtext import _parse_url  # noqa: E402

_REL = ' rel="nofollow noopener noreferrer"'


def _legacy_parse_url(s: str) -> str:
    """The pre-scanner regex implementation (kept here as the oracle),
    with the hardened angle-URL character class (no whitespace or raw
    HTML delimiters ``<``, ``>``, ``"``, ``'`` inside ``href``)."""
    s = re.sub(
        r"((?:^|[\s(>]))(h?ttps?://(?:(?!&gt;&gt;)[^\s<>\"'])+[^\s<>\"'.])",
        r'\1<a href="\2"' + _REL + r'>\2</a>',
        s,
    )
    s = re.sub(
        r"&lt;&lt;(h?ttps?://(?:(?!&gt;&gt;)[^\s<>\"'])+)\|((?:(?!&gt;&gt;).)+)&gt;&gt;",
        r'<a href="\1"' + _REL + r'>\2</a>',
        s,
    )
    s = re.sub(
        r"&lt;&lt;(h?ttps?://(?:(?!&gt;&gt;)[^\s<>\"'])+)&gt;&gt;",
        r'<a href="\1"' + _REL + r'>\1</a>',
        s,
    )
    s = re.sub(
        r"((?:^|[\s>]))&quot;((?:(?!&quot;).)+)&quot;:(h?ttps?://[^\s<>\"']+[^\s<>\"'.])",
        r'\1<a href="\3"' + _REL + r'>\2</a>',
        s,
    )
    return s.replace('<a href="ttp', '<a href="http')


#: Fuzz alphabet: HTML-escaped text fragments plus balanced inline tags
#: (in real ``dtext_parse``, raw ``<``, ``>``, ``"`` only appear inside
#: already-emitted balanced HTML tags, never as stray characters).
_FUZZ_TOKENS = [
    "http://", "https://", "ttp://", "ttps://", "http", "ttp", "tp",
    "&lt;&lt;", "&gt;&gt;", "&lt;", "&gt;", "&quot;", "&", "gt", "lt",
    "quot", ";", "<strong>", "</strong>", "(", ")", "|", ".", "\n", "\t", " ",
    "a", "b", "0", "x", "label", "www", ".", ".",
]


def test_url_scanner_matches_legacy_regex_fuzz():
    import random

    rng = random.Random(20261110)
    href_re = re.compile(r'<a href="([^"]*)"')
    for _ in range(20_000):
        s = "".join(rng.choices(_FUZZ_TOKENS, k=rng.randint(1, 24)))
        out = _parse_url(s)
        # Security invariant: every generated href starts with http(s)://
        # and contains no whitespace or raw HTML delimiters (<, >, ", ').
        for href in href_re.findall(out):
            assert href.startswith(("http://", "https://")), (s, out, href)
            assert not re.search(r"[\s<>\"']", href), (s, out, href)
        legacy = _legacy_parse_url(s)
        # Where the legacy regex itself does not nest a tag inside an href
        # attribute (the exact breakout bug fixed by tag-aware scanning),
        # the linear scanner matches it byte-for-byte.
        if all(not re.search(r"[\s<>\"']", h) for h in href_re.findall(legacy)):
            if "<strong>" not in s and "</strong>" not in s:
                assert out == legacy, (
                    f"divergence on {s!r}:\n new: {out!r}\nold: {legacy!r}"
                )
    # longer structured cases (still cheap for the legacy oracle)
    structured = [
        "&lt;&lt;http://a|b&gt;&gt; " * 50,
        "&quot;L&quot;:http://x " * 80,
        "http://a " * 200,
        "&lt;&lt;http://" + "a" * 5000,
        "http://" + "." * 3000,
        "&quot;" + "m" * 2000 + "&quot;:http://" + "z" * 2000,
        ("&lt;&lt;http://p " * 300) + "http://end",
        "xhttp://a yttps://b (ttp://c >ttps://d",
    ]
    for s in structured:
        assert _parse_url(s) == _legacy_parse_url(s), f"divergence on {s[:80]!r}..."


def test_url_scanner_is_linear_on_adversarial_input():
    # The legacy regexes took ~0.9 s on 40 KB of this shape (and scale
    # quadratically); the scanner must stay linear.
    import time

    def build(n_prefix: int) -> str:
        return "&lt;&lt;http://" * n_prefix + "a" * 20_000

    t0 = time.perf_counter()
    out1 = _parse_url(build(1_000))
    t1 = time.perf_counter() - t0
    t0 = time.perf_counter()
    out2 = _parse_url(build(2_000))
    t2 = time.perf_counter() - t0
    # doubling the adversarial prefix run must not 4x the runtime (quadratic)
    assert t2 < max(4.0 * t1, 0.25), f"quadratic growth: {t1:.4f}s -> {t2:.4f}s"
    assert t2 < 2.0, f"scanner too slow on 60 KB adversarial input: {t2:.4f}s"
    # and nothing was linkified (no terminator)
    assert out1 == build(1_000)
    assert out2 == build(2_000)


def test_unclosed_openers_parse_in_linear_time():
    """Regression: the ``(.+?)`` pair regexes were O(n²) on bodies full of
    unclosed openers (measured 17s for 80KB of ``[[ `` before the linear
    scanners landed) — an anonymous CPU DoS via /wiki/preview/ and, since
    wiki and forum bodies have no length cap, a stored one."""
    import time

    for payload in ("[[ " * 40000, "[b]" * 40000, "[spoiler]x " * 20000):
        t0 = time.perf_counter()
        dtext_parse(payload)
        assert time.perf_counter() - t0 < 5.0, f"quadratic behaviour back in: {payload[:12]!r}"


def test_interleaved_block_closers_cannot_escape_container():
    """``[quote][spoiler]…[/quote][/spoiler]`` — the closers arrive in
    the wrong order. The old two-independent-counter version kept BOTH
    closers and emitted ``…</div></blockquote></div>`` — three ``</div>``
    against two open ``<div>`` — and the extra one closed the
    surrounding comment/forum container in the browser DOM. Strict LIFO:
    the mismatched ``[/quote]`` is dropped where it sits (the innermost
    open block was the spoiler); the quote it failed to close is
    finished by the end-of-body balancer, so the body stays balanced."""
    out = dtext_parse("[quote][spoiler]\nhi[/quote][/spoiler]")
    assert out.count('<div class="spoilertext" style="display: none">') == 1
    # the body is balanced: every structural opener has exactly one
    # closer (the old bug left a third, unpaired </div> escaping the
    # surrounding container)
    assert out.count("<div") == out.count("</div>")
    assert out.count("<blockquote><div>") == out.count("</div></blockquote>")
    assert "hi" in out


def test_href_cannot_break_out_of_attribute():
    """Regression: attribute breakout via quotes in auto-linked URLs.
    The body is HTML-escaped before the link passes run, so user input
    can never produce a raw " inside a generated href (its quotes
    arrive as &quot; entities, which the browser decodes *inside* the
    attribute value); and only http(s) schemes are auto-linked, so
    javascript:/data: URLs pass through as plain text."""
    out = dtext_parse('<<http://X"|onmouseover="alert(1)>>')
    assert (
        out
        == '<a href="http://X&quot;" rel="nofollow noopener noreferrer">'
        "onmouseover=&quot;alert(1)</a>"
    )
    out = dtext_parse('"label":http://evil.com"onload="alert(1)')
    assert '<a href="http://evil.com&quot;onload=&quot;alert(1)"' in out
    for scheme in (
        "javascript:alert(1)",
        "data:text/html;base64,PHNjcmlwdD4=",
    ):
        assert "<a href" not in dtext_parse(f"link {scheme} here")
