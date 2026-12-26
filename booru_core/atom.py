"""
Atom feed rendering — Moebooru ``post#atom``.

Moebooru serves the latest posts as an Atom feed (``app/views/post/
index.atom.builder`` + ``_post_atom.html.erb``): up to 40 posts honouring
the ``tags`` search query, each entry titled ``"<tags> [WxH]"`` with the
post's preview as an ``enclosure`` link, the cached tags as the summary,
an HTML body (image link, plus dimension/source when ``?verbose``), and
the uploader as the author.

youjo renders the XML directly (no Rails builder) but keeps Moebooru's
content semantics. Timestamps use the same Rails-style ISO 8601 (UTC,
millisecond) as the JSON API; ``type="html"`` content is escaped per
RFC 4282 §2.4.5.
"""
from __future__ import annotations

import re
from urllib.parse import quote, urlsplit
from xml.sax.saxutils import escape

from booru_core.models import Post, _iso8601

ATOM_XMLNS = "http://www.w3.org/2005/Atom"

#: Moebooru ``Post.generate_sql(..., limit: 40)``.
ATOM_LIMIT = 40

# XML 1.0 illegal C0 control characters (keep TAB \x09, LF \x0a, CR \x0d).
_XML_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")


def _clean_xml(value) -> str:
    return _XML_CTRL_RE.sub("", str(value))


def _text(value) -> str:
    """Escape a value for use as XML character data (``& < >``)."""
    return escape(_clean_xml(value))


def _attr(value) -> str:
    """Escape a value for use inside a double-quoted XML attribute."""
    return escape(_clean_xml(value), {'"': "&quot;"})


def _cdata(value: str) -> str:
    """Wrap sanitized text in a CDATA section, neutralizing any ``]]>``."""
    return "<![CDATA[" + _clean_xml(value).replace("]]>", "]]]]><![CDATA[>") + "]]>"


def _entry_content(post, post_url: str, preview_url: str, verbose: bool) -> str:
    """Moebooru ``_post_atom.html.erb`` — the entry's HTML body.

    An image (linked to the post) always; when ``verbose`` is set a
    "Image data" list with the dimensions and, if present, the source.
    (Moebooru's template leaves the ``<li>`` elements unclosed; that
    quirk is preserved.)
    """
    html = (
        f'<a href="{_attr(post_url)}">'
        f'<img src="{_attr(preview_url)}" alt=""></a>'
    )
    if verbose:
        html += "<p>Image data:</p><ul>"
        html += f"<li>Dimension: {post.width}x{post.height}"
        if post.source:
            src = post.source.strip()
            # only link http(s) sources: the feed's <content type="html">
            # is decoded by feed readers, where a javascript:/data: URI in
            # the href would execute. A leading space/control is NOT a
            # scheme per RFC 3986 (urlsplit(" javascript:...").scheme ==
            # "") yet WHATWG-URL browsers strip it and DO execute the
            # URI, so require an explicit http/https scheme — never "".
            scheme = urlsplit(src).scheme.lower()
            if scheme in ("http", "https"):
                html += (
                    f'<li>Source: <a href="{_attr(src)}" rel="nofollow">'
                    f"{_text(src)}</a>"
                )
            else:
                html += f"<li>Source: {_text(src)}</li>"
        html += "</ul>"
    return html


def post_atom_feed(
    posts, *, request, tags_query: str = "", verbose: bool = False,
    app_name: str = "youjo",
) -> str:
    """Build the Atom feed XML for a list of posts (newest first).

    ``request`` supplies the absolute base URL; ``tags_query`` is echoed
    into the feed's id/self link (Moebooru passes ``params[:tags]`` to the
    index url).
    """
    index_path = "/" if not tags_query else "/?tags=" + quote(tags_query, safe="")
    index_url = request.build_absolute_uri(index_path)

    out = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        f'<feed xmlns="{ATOM_XMLNS}">',
        f"  <id>{_text(index_url)}</id>",
        f"  <title>{_text(app_name)}</title>",
    ]
    if posts:
        out.append(f"  <updated>{_iso8601(posts[0].created_at)}</updated>")
    out.append(f'  <link href="{_attr(index_url)}"/>')

    for post in posts:
        if getattr(post, "status", None) == Post.STATUS_DELETED:
            continue
        post_url = request.build_absolute_uri(f"/post/{post.id}/")
        preview_url = request.build_absolute_uri(post.preview_url)
        title = f"{post.cached_tags} [{post.width}x{post.height}]"
        creator = post.creator
        author_name = creator.username if creator else "Anonymous"
        author_uri = (
            request.build_absolute_uri(f"/user/{creator.username}/")
            if creator
            else request.build_absolute_uri("/user/")
        )
        content = _entry_content(post, post_url, preview_url, verbose)

        out += [
            "  <entry>",
            f"    <id>{_text(post_url)}</id>",
            f"    <updated>{_iso8601(post.updated_at)}</updated>",
            f"    <title>{_text(title)}</title>",
            f'    <link rel="enclosure" href="{_attr(preview_url)}"/>',
            f"    <summary>{_text(post.cached_tags)}</summary>",
            f'    <content type="html">{_text(content)}</content>',
            "    <author>",
            f"      <name>{_text(author_name)}</name>",
            f"      <uri>{_text(author_uri)}</uri>",
            "    </author>",
            "  </entry>",
        ]

    out.append("</feed>")
    return "\n".join(out)


#: Moebooru ``post#piclens``: 16 posts per page (MediaRSS 2.0).
PICLENS_PER_PAGE = 16

_PICLENS_MIME = {
    "jpg": "image/jpeg",
    "jpeg": "image/jpeg",
    "png": "image/png",
    "gif": "image/gif",
    "webp": "image/webp",
    "avif": "image/avif",
    "jxl": "image/jxl",
    "mp4": "video/mp4",
    "webm": "video/webm",
}


def post_piclens_feed(
    posts,
    *,
    request,
    tags_query: str = "",
    page: int = 1,
    has_next: bool = False,
    app_name: str = "youjo",
) -> str:
    """Build Moebooru's ``post/piclens.rss`` MediaRSS 2.0 feed."""
    root_url = request.build_absolute_uri("/")
    self_url = request.build_absolute_uri()

    def _page_url(p: int) -> str:
        qs_parts = [f"page={p}"]
        if tags_query:
            qs_parts.append("tags=" + quote(tags_query, safe=""))
        return request.build_absolute_uri("/post/piclens?" + "&".join(qs_parts))

    title = f"{app_name}/{tags_query}" if tags_query else f"{app_name}/"
    out = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<rss version="2.0" xmlns:media="http://search.yahoo.com/mrss/" xmlns:atom="http://www.w3.org/2005/Atom">',
        "  <channel>",
        f"    <title>{_text(title)}</title>",
        f"    <link>{_text(root_url)}</link>",
        f'    <atom:link rel="self" href="{_attr(self_url)}"/>',
        f"    <description>{_text(app_name)} PicLens RSS Feed</description>",
    ]
    if page > 1:
        out.append(f'    <atom:link rel="previous" href="{_attr(_page_url(page - 1))}"/>')
    if has_next:
        out.append(f'    <atom:link rel="next" href="{_attr(_page_url(page + 1))}"/>')

    for post in posts:
        if getattr(post, "status", None) == Post.STATUS_DELETED:
            continue
        post_url = request.build_absolute_uri(f"/post/{post.id}/")
        preview_url = request.build_absolute_uri(post.preview_url)
        content_path = post.sample_url or post.file_url
        content_url = request.build_absolute_uri(content_path)
        ext = content_path.rsplit(".", 1)[-1].lower() if "." in content_path else post.file_ext.lower()
        mime = _PICLENS_MIME.get(ext, "application/octet-stream")
        cdata_img = f'<img src="{_attr(preview_url)}" alt="{_attr(post.cached_tags)}"/>'
        out += [
            "    <item>",
            f"      <title>{_text(post.cached_tags)}</title>",
            f"      <link>{_text(post_url)}</link>",
            f"      <guid>{_text(post_url)}</guid>",
            f"      <description>{_cdata(cdata_img)}</description>",
            f'      <media:thumbnail url="{_attr(preview_url)}"/>',
            f'      <media:content url="{_attr(content_url)}" type="{_attr(mime)}"/>',
            "    </item>",
        ]

    out += [
        "  </channel>",
        "</rss>",
    ]
    return "\n".join(out)
