// youjo — vanilla-JS port of Moebooru's fullscreen post browser
// (app/javascript/src/classes/browser_view.js + thumbnail_view.js +
// post_loader.js + the browse.html.erb inline script), over the same
// /post.json contract.
//
// URL hash (Moebooru post#browse): #<id>[-F|-<frame>][/<tags>]
//   #12345          post 12345
//   #12345-F        post 12345, full image
//   #/pool:7        search "pool:7"
//   #/fox blue      search "fox blue"
//   #12345/fox blue post 12345 within the search "fox blue"
//
// Keys (Moebooru InputHandler): A/PageUp previous, S/PageDown next,
// 1/2/3/` vote, F tag box, V zoom, Space thumb bar, arrows scroll
// thumbs, Esc blur, ? help.
(function () {
  "use strict";

  var viewer = window.BROWSE_VIEWER || {};

  var $ = function (sel, root) { return (root || document).querySelector(sel); };
  var $$ = function (sel, root) {
    return Array.prototype.slice.call((root || document).querySelectorAll(sel));
  };

  // ------------------------------------------------------------------
  // State
  // ------------------------------------------------------------------
  var posts = [];        // current search results (api_version 2 posts)
  var tagTypes = {};     // tag name -> type label
  var myVotes = {};      // post id -> my score
  var pools = {};        // pool id -> pool object
  var poolPosts = {};    // post id -> [pool_post, ...]
  var byId = {};         // post id -> post (search results + id lookups)
  var tags = null;       // current search string, or null (post-only URL)
  var displayedId = null;
  var displayedFrame = -1;  // -1 = main image (youjo posts have no frames)
  var zoomed = false;
  var thumbBarShown = true;
  var canExtend = true;
  var extending = false;
  var extendedThisSearch = false;
  var blacklistOverrideId = null;
  var img = null;

  var browserEl = $("#post-browser");
  var scrollerEl = $(".post-browser-scroller", browserEl);
  var postsUl = $(".post-browser-posts", browserEl);
  var noResultsEl = $(".post-browser-no-results", browserEl);
  var tagsInput = $(".post-browser-tags-form", browserEl);
  var imageBox = $(".image-box");
  var imageContainer = $(".image-container");
  var postInfoEl = $(".post-info");
  var blacklistedEl = $(".blacklisted-message");
  var helpEl = $("#browse-help");
  var hoverOverlay = $(".browser-thumb-hover-overlay", browserEl);
  var hoverOverlayImg = hoverOverlay ? hoverOverlay.querySelector("img") : null;
  var hoverOverlayId = null;  // post id of the post the overlay is showing
  var navEl = $("#image-navigator");
  var navImg = navEl ? $(".image-navigator-img", navEl) : null;
  var navBox = navEl ? $(".image-navigator-box", navEl) : null;
  var navImgSrc = "";
  var thumbEls = [];
  var currentThumbEl = null;
  var editForm = $(".post-edit", postInfoEl);
  var editOpen = false;
  var frameOverlay = $("#frame-editor-overlay");
  var frameEditorEl = $(".frame-editor", postInfoEl);
  var frameEditorOpen = false;
  var frameEditorDraft = [];
  var frameEditorActiveIdx = -1;
  var frameEditorDirty = false;
  var frameDragStart = null;
  var frameDragEl = null;

  function postHasFrames(post) {
    return !!(post && Array.isArray(post.frames) && post.frames.length > 0);
  }
  function activeFrameObj(post) {
    if (!postHasFrames(post) || displayedFrame < 0 || displayedFrame >= post.frames.length) {
      return null;
    }
    return post.frames[displayedFrame];
  }

  // ------------------------------------------------------------------
  // URL hash (Moebooru normalize_hash / denormalize_hash)
  // ------------------------------------------------------------------
  function parseHash() {
    var rawHash = location.hash.slice(1);
    var path;
    try {
      path = decodeURIComponent(rawHash);
    } catch (e) {
      path = rawHash;
    }
    var out = { id: null, frame: null, tags: null };
    if (path === "") return out;
    // Moebooru normalize_hash: a leading "/" means the whole rest is tags
    // (search-only hash, e.g. /post/browse#/angel) — parsed even with no id
    if (path[0] === "/") {
      out.tags = path.substr(1);
      return out;
    }
    var idPart = path.split("/")[0];
    var parts = idPart.split("-");
    // Moebooru validates with isNaN(parseInt(post_id))
    if (parts[0] !== "" && !isNaN(parseInt(parts[0], 10))) {
      out.id = parseInt(parts[0], 10);
      if (parts[1] === "F") out.frame = -1;
      else if (parts[1] !== undefined) out.frame = parseInt(parts[1], 10);
    }
    if (path.substr(idPart.length, 1) === "/") {
      out.tags = path.substr(idPart.length + 1);
    }
    return out;
  }

  function buildHash() {
    var s = "";
    if (displayedId != null) {
      s += String(displayedId);
      var def = postHasFrames(byId[displayedId]) ? 0 : -1;
      if (displayedFrame !== def) {
        s += displayedFrame === -1 ? "-F" : "-" + displayedFrame;
      }
    }
    if (tags != null) {
      // Moebooru only escapes % and ?; we encode fully so the URL is
      // always well-formed (round-trips through decodeURIComponent).
      s += "/" + encodeURIComponent(tags);
    }
    return s;
  }

  function updateHash() {
    var h = "#" + buildHash();
    if (location.hash !== h) {
      // pushState (not a raw hash write): no spurious hashchange event
      history.pushState(null, "", h);
    }
  }

  // ------------------------------------------------------------------
  // Small UI helpers
  // ------------------------------------------------------------------
  var noticeTimer = null;
  var noticeEl = null;
  function notice(msg) {
    if (!noticeEl) {
      noticeEl = document.createElement("div");
      noticeEl.style.cssText =
        "position:absolute;top:0;left:50%;transform:translateX(-50%);" +
        "z-index:30;background:#050;color:#fff;padding:0.4em 1em;" +
        "border:1px solid #8f8;display:none;";
      $("#post-content").appendChild(noticeEl);
    }
    noticeEl.textContent = msg;
    noticeEl.style.display = "block";
    if (noticeTimer) clearTimeout(noticeTimer);
    noticeTimer = setTimeout(function () { noticeEl.style.display = "none"; }, 2000);
  }

  function numberToHumanSize(bytes) {
    if (!bytes) return "0 B";
    var units = ["B", "KB", "MB", "GB", "TB"];
    var i = Math.floor(Math.log(bytes) / Math.log(1024));
    i = Math.min(i, units.length - 1);
    var v = bytes / Math.pow(1024, i);
    return (i === 0 ? v : v.toFixed(2)) + " " + units[i];
  }

  function fileExtension(path) {
    var m = String(path).match(/.*\.([^.]+)$/);
    return m ? m[1].toUpperCase() : "";
  }

  function timeago(unixSeconds) {
    var s = Math.max(0, Math.floor(Date.now() / 1000) - unixSeconds);
    if (s < 60) return s + (s === 1 ? " second ago" : " seconds ago");
    var m = Math.floor(s / 60);
    if (m < 60) return m + (m === 1 ? " minute ago" : " minutes ago");
    var h = Math.floor(m / 60);
    if (h < 24) return h + (h === 1 ? " hour ago" : " hours ago");
    var d = Math.floor(h / 24);
    if (d < 30) return d + (d === 1 ? " day ago" : " days ago");
    var mo = Math.floor(d / 30);
    if (mo < 12) return mo + (mo === 1 ? " month ago" : " months ago");
    var y = Math.floor(mo / 12);
    return y + (y === 1 ? " year ago" : " years ago");
  }

  function esc(s) {
    return String(s).replace(/[&<>"']/g, function (c) {
      return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c];
    });
  }

  // ------------------------------------------------------------------
  // Blacklist overlay — Moebooru post.js match_tags semantics: the
  // post's tags plus the rating:/status: metas; a line matches when
  // the post has ALL of its plain tokens and NONE of its '-' tokens
  // (a run-together rating meta like "rating:eloli" normalises to the
  // meta). Same matching main.js applies on the post index.
  // ------------------------------------------------------------------
  function isBlacklisted(post) {
    var lines = viewer.blacklisted_tags || [];
    if (!lines.length) return false;
    var matchTags = post.tags.split(/\s+/).filter(function (t) { return t !== ""; });
    matchTags.push("rating:" + String(post.rating).charAt(0));
    matchTags.push("status:" + post.status);
    for (var i = 0; i < lines.length; i++) {
      var s = lines[i].replace(/(rating:[qes])\w+/, "$1");
      var tokens = s.split(/\s+/).filter(function (t) { return t !== ""; });
      if (!tokens.length) continue;
      var matches = true;
      for (var j = 0; j < tokens.length; j++) {
        var tok = tokens[j];
        if (tok.charAt(0) === "-") {
          if (matchTags.indexOf(tok.slice(1)) >= 0) { matches = false; break; }
        } else if (matchTags.indexOf(tok) < 0) {
          matches = false; break;
        }
      }
      if (matches) return true;
    }
    return false;
  }

  // ------------------------------------------------------------------
  // Data (Moebooru PostLoader)
  // ------------------------------------------------------------------
  var seq = 0;
  function search(newTags, opts) {
    opts = opts || {};
    tags = newTags;
    extendedThisSearch = false;
    var limit = opts.extending ? 1000 : 100;
    var poolM = newTags.match(/\bpool:(\d+)/);
    var poolId = poolM ? parseInt(poolM[1], 10) : null;
    if (poolId != null) limit = 1000;
    // Moebooru: "holds:false <tags> limit:<n>" unless query explicitly specifies holds:
    var query = (/\bholds:/i.test(newTags) ? "" : "holds:false ") + newTags + " limit:" + limit;
    var mySeq = ++seq;
    extending = opts.extending;
    // Moebooru keeps the tag box in sync with the searched tags
    tagsInput.value = newTags;
    fetch("/post.json?tags=" + encodeURIComponent(query) +
      "&api_version=2&filter=1&include_tags=1&include_votes=1&include_pools=1",
      { credentials: "same-origin" })
      .then(function (r) { return r.json(); })
      .then(function (resp) {
        if (mySeq !== seq) return;  // superseded by a newer search
        extending = false;
        if (opts.extending) extendedThisSearch = true;
        var prevPosts = posts;
        posts = resp.posts || [];
        tagTypes = resp.tags || {};
        myVotes = resp.votes || {};
        pools = {};
        (resp.pools || []).forEach(function (p) { pools[p.id] = p; });
        poolPosts = {};
        (resp.pool_posts || []).forEach(function (pp) {
          (poolPosts[pp.post_id] = poolPosts[pp.post_id] || []).push(pp);
        });
        posts.forEach(function (p) { byId[p.id] = p; });
        // Check if an extension kept the exact rendered prefix so renderThumbs
        // can append only the newly loaded tail instead of rebuilding 1,000 LIs.
        var appendFrom = 0;
        if (opts.extending && prevPosts.length > 0 && posts.length >= prevPosts.length &&
            thumbEls.length === prevPosts.length) {
          var prefixSame = true;
          for (var pi = 0; pi < prevPosts.length; pi++) {
            if (posts[pi].id !== prevPosts[pi].id) { prefixSame = false; break; }
          }
          if (prefixSame) appendFrom = prevPosts.length;
        }
        // Moebooru: fewer results than requested -> end of results
        canExtend = posts.length >= limit && poolId == null;
        onSearchResults(opts, appendFrom);
      })
      .catch(function () {
        if (mySeq !== seq) return;
        extending = false;
        notice("Error loading posts");
      });
  }

  function loadPostById(id, cb) {
    // Moebooru load_post_id_data: tags=id:<id>
    fetch("/post.json?tags=" + encodeURIComponent("id:" + id) +
      "&api_version=2&filter=1&include_tags=1&include_votes=1&include_pools=1",
      { credentials: "same-origin" })
      .then(function (r) { return r.json(); })
      .then(function (resp) {
        var p = (resp.posts || [])[0];
        if (!p) {
          notice("Post #" + id + " doesn't exist");
          return;
        }
        byId[p.id] = p;
        var listIdx = indexOfPost(p.id);
        if (listIdx >= 0) posts[listIdx] = p;
        if (resp.tags) Object.assign(tagTypes, resp.tags);
        if (resp.votes) Object.assign(myVotes, resp.votes);
        cb(p);
      })
      .catch(function () { notice("Error loading post #" + id); });
  }

  // Moebooru ThumbnailView.loaded_posts_event result modes. The hash is
  // written once per completed search (Moebooru's set_deferred), so a
  // search + its jump-to-first land in a single history entry.
  function onSearchResults(opts, appendFrom) {
    renderThumbs(appendFrom || 0);
    noResultsEl.style.display = posts.length ? "none" : "block";
    var idx = indexOfPost(displayedId);
    if (opts.extending) {
      // re-center where the user was scrolling (Moebooru finds the old
      // centered post in the new results); the extension is a superset of
      // the same query, so the old index is still valid
      centerThumbs(centeredIdx);
    } else if (opts.mode === "center-on-first") {
      // tag clicks: center on the first result, keep the displayed post
      centerThumbs(0);
    } else if (opts.mode === "jump-to-first" || displayedId == null) {
      if (posts.length) {
        centerThumbs(0);
        setPost(posts[0].id, -1, { noHashChange: true });
      }
    } else {
      // center-on-current
      centerThumbs(idx >= 0 ? idx : 0);
    }
    // Moebooru: no search (post-only URL) -> hide the thumb bar
    showThumbBar(tags != null);
    // an async extension re-renders the strip; restore the hover preview
    // under the cursor (Moebooru loaded_posts -> center_on_post_for_scroll)
    reexpandUnderCursor();
    updateHash();
  }

  // ------------------------------------------------------------------
  // Thumbnail strip (Moebooru ThumbnailView)
  // ------------------------------------------------------------------
  function indexOfPost(id) {
    if (id == null) return -1;
    for (var i = 0; i < posts.length; i++) {
      if (posts[i].id === id) return i;
    }
    return -1;
  }

  function renderThumbs(appendFrom) {
    appendFrom = appendFrom || 0;
    if (appendFrom === 0) {
      hideHoverOverlay();  // new search: drop any stale hover preview
      postsUl.textContent = "";
      thumbEls = [];
      currentThumbEl = null;
    }
    var frag = document.createDocumentFragment();
    var encodedTags = tags != null ? "/" + encodeURIComponent(tags) : "";
    for (var i = appendFrom; i < posts.length; i++) {
      var p = posts[i];
      var li = document.createElement("li");
      li.dataset.idx = String(i);
      if (p.id === displayedId) {
        li.className = "current-post-thumb";
        currentThumbEl = li;
      }
      var a = document.createElement("a");
      a.href = "#" + p.id + encodedTags;
      var im = document.createElement("img");
      im.src = p.preview_url;
      im.alt = "#" + p.id;
      im.title = p.tags;
      im.loading = "lazy";
      im.decoding = "async";
      a.appendChild(im);
      li.appendChild(a);
      thumbEls.push(li);
      frag.appendChild(li);
    }
    postsUl.appendChild(frag);
  }

  // The thumbnail strip is scrolled by dragging (Moebooru puts a DragElement
  // on #post-browser) and by the mouse wheel (Moebooru's document-level
  // mousewheel handler). A press that did not drag still selects the post.
  var thumbDrag = null;    // { x, scroll, moved }
  var justDragged = false; // suppress the click that a drag ends with
  var centeredIdx = 0;     // thumbnail the strip is centred on (kept in sync
                           // with centreThumbs, so fast wheeling doesn't read
                           // a mid-animation scrollLeft)

  postsUl.addEventListener("click", function (e) {
    if (justDragged) { justDragged = false; return; }
    var li = e.target.closest("li[data-idx]");
    if (!li) return;
    e.preventDefault();
    var i = parseInt(li.dataset.idx, 10);
    if (posts[i]) setPost(posts[i].id, -1, {});
  });

  // Drag the strip horizontally (Moebooru ThumbnailView DragElement): the
  // scroll follows the cursor 1:1; a press that never moves is a click.
  scrollerEl.addEventListener("mousedown", function (e) {
    if (e.button !== 0) return;
    justDragged = false;
    thumbDrag = { x: e.clientX, scroll: scrollerEl.scrollLeft, moved: false };
    e.preventDefault();
  });
  document.addEventListener("mousemove", function (e) {
    if (!thumbDrag) return;
    var dx = e.clientX - thumbDrag.x;
    if (!thumbDrag.moved && Math.abs(dx) > 4) thumbDrag.moved = true;
    if (thumbDrag.moved) {
      scrollerEl.scrollLeft = thumbDrag.scroll - dx;
      reexpandUnderCursor();  // Moebooru: ondrag re-resolves the hover preview
    }
  });
  document.addEventListener("mouseup", function () {
    if (!thumbDrag) return;
    if (thumbDrag.moved) {
      justDragged = true;
      centeredIdx = centeredThumbIdx();  // strip is at rest; re-sync
      reexpandUnderCursor();
      needMorePosts();  // Moebooru: ondrag -> center_on_post -> need-more
    }
    thumbDrag = null;
  });

  // Index of the thumbnail nearest the scroller's centre.
  function centeredThumbIdx() {
    var lis = thumbEls.length ? thumbEls : $$(".post-browser-posts li");
    if (!lis.length) return -1;
    var mid = scrollerEl.scrollLeft + scrollerEl.clientWidth / 2;
    var best = 0, bestDist = Infinity;
    for (var i = 0; i < lis.length; i++) {
      var c = lis[i].offsetLeft + lis[i].clientWidth / 2;
      var d = Math.abs(c - mid);
      if (d < bestDist) { bestDist = d; best = i; }
    }
    return best;
  }

  // Moebooru ThumbnailView.scroll: move the strip one thumbnail without
  // changing the displayed post.
  function scrollThumbs(dir) {
    var len = thumbEls.length || posts.length;
    if (!len) return;
    var idx = centeredIdx + dir;
    if (idx < 0) idx = 0;
    if (idx >= len) idx = len - 1;
    centerThumbs(idx);
    reexpandUnderCursor();  // Moebooru scroll: re-hover the thumb under the cursor
  }

  // Moebooru document_mouse_wheel_event: the wheel is consumed everywhere on
  // the browse page. With the thumb bar shown the strip steps one thumbnail
  // (up = left); with it hidden the main image navigates (up = previous).
  window.addEventListener("wheel", function (e) {
    if (e.target && e.target.closest && e.target.closest(".post-info")) return;
    e.preventDefault();
    var delta = e.deltaY || 0;
    if (!delta && typeof e.wheelDelta === "number") delta = -e.wheelDelta;
    var up = delta < 0;
    if (thumbBarShown) {
      scrollThumbs(up ? -1 : 1);
    } else {
      nextPost(up);  // prev = up
    }
  }, { passive: false });

  // ------------------------------------------------------------------
  // Hover preview (Moebooru ThumbnailView.expand_post): hovering a
  // thumbnail pops up a larger preview of it, centred on the thumbnail and
  // floating just above the bottom bar (over the main image). Shown on
  // thumbnail mouseover, hidden when the mouse leaves the whole bar.
  // ------------------------------------------------------------------
  function hideHoverOverlay() {
    hoverOverlayId = null;
    if (hoverOverlay) hoverOverlay.style.display = "none";
  }

  function expandPost(postIdx) {
    if (!hoverOverlay || !hoverOverlayImg) return;
    var post = posts[postIdx];
    if (!thumbBarShown || postIdx == null || !post || post.status === "deleted") {
      hideHoverOverlay();
      return;
    }
    var thumb = thumbEls[postIdx] || $$(".post-browser-posts li")[postIdx];
    if (!thumb) { hideHoverOverlay(); return; }
    hoverOverlayId = post.id;
    var imageWidth = post.actual_preview_width || post.preview_width ||
      post.sample_width || 0;
    // Centre on the thumbnail (on-screen coords, so scroller offset is
    // already accounted for), relative to #post-browser.
    var browserRect = browserEl.getBoundingClientRect();
    var thumbRect = thumb.getBoundingClientRect();
    var thumbCenterRel = (thumbRect.left + thumbRect.width / 2) - browserRect.left;
    var left = thumbCenterRel - imageWidth / 2;
    var bottomBar = $(".browser-bottom-bar", browserEl);
    hoverOverlay.style.bottom = (bottomBar ? bottomBar.offsetHeight : 0) + "px";
    hoverOverlay.style.left = left + "px";
    // Clip the right edge if the preview overflows the viewport (Moebooru).
    hoverOverlay.style.maxWidth = (left + imageWidth > window.innerWidth)
      ? (window.innerWidth - left) + "px" : "";
    hoverOverlayImg.width = imageWidth;
    hoverOverlayImg.src = post.preview_url || post.sample_url;
    hoverOverlay.style.display = "block";
  }

  postsUl.addEventListener("mouseover", function (e) {
    var li = e.target.closest("li[data-idx]");
    if (li) expandPost(parseInt(li.dataset.idx, 10));
  });

  // Moebooru container_mousemove_event: remember the cursor position so the
  // hover preview can be re-resolved after the strip moves under it.
  var lastMouseX = null, lastMouseY = null;
  browserEl.addEventListener("mousemove", function (e) {
    lastMouseX = e.clientX;
    lastMouseY = e.clientY;
  });

  // Moebooru center_on_post_for_scroll: after the strip moves, re-expand the
  // thumbnail under the cursor. Browsers are badly broken here — no
  // mouseover fires when content scrolls under a stationary pointer — so
  // without this the overlay sticks on the old thumb while wheeling or
  // dragging the strip.
  function reexpandUnderCursor() {
    if (!thumbBarShown) return;
    hideHoverOverlay();  // first: elementFromPoint must not hit the overlay
    if (lastMouseX == null) return;
    var el = document.elementFromPoint(lastMouseX, lastMouseY);
    var li = (el && el.closest) ? el.closest("li[data-idx]") : null;
    if (li && postsUl.contains(li)) expandPost(parseInt(li.dataset.idx, 10));
  }

  browserEl.addEventListener("mouseleave", hideHoverOverlay);
  if (hoverOverlay) {
    hoverOverlay.addEventListener("click", function (e) {
      e.preventDefault();
      if (hoverOverlayId != null) setPost(hoverOverlayId, -1, {});
    });
  }

  function centerThumbs(idx) {
    var lis = $$(".post-browser-posts li");
    if (!lis.length) return;
    if (idx < 0) idx = 0;
    if (idx >= lis.length) idx = lis.length - 1;
    // Moebooru center_on_post: re-centring past three-quarters of the loaded
    // results transparently extends the search (100 -> 1000 posts, same
    // query), so the strip keeps scrolling until the last post in the index.
    if (idx > posts.length * 3 / 4) needMorePosts();
    if (!thumbBarShown) return;
    centeredIdx = idx;  // track the intended centre
    var el = lis[idx];
    var target = el.offsetLeft - (scrollerEl.clientWidth - el.clientWidth) / 2;
    // Moebooru re-centres with an instant jump (CSS left on the scroller, no
    // transition), so the hover re-resolve right after can hit-test the
    // final position.
    scrollerEl.scrollLeft = Math.max(0, target);
  }

  function markCurrentThumb() {
    if (currentThumbEl) {
      currentThumbEl.className = "";
      currentThumbEl = null;
    }
    var idx = indexOfPost(displayedId);
    if (idx >= 0 && thumbEls[idx]) {
      thumbEls[idx].className = "current-post-thumb";
      currentThumbEl = thumbEls[idx];
    }
  }

  function showThumbBar(shown) {
    var wasShown = thumbBarShown;
    thumbBarShown = shown;
    browserEl.style.display = shown ? "block" : "none";
    postInfoEl.style.display = shown && displayedId != null ? "block" : "none";
    if (!shown) hideHoverOverlay();  // Moebooru: no hover preview when hidden
    if (shown && !wasShown && displayedId != null) {
      // re-shown after being hidden: re-centre on the current post (and
      // re-sync centeredIdx) in case the post changed while it was hidden.
      // Only on a hidden->shown transition, so the search flow's own
      // centering (e.g. center-on-first) is not overridden.
      centerThumbs(indexOfPost(displayedId));
      reexpandUnderCursor();
    }
    fitImage();
  }

  // ------------------------------------------------------------------
  // Display (Moebooru BrowserView)
  // ------------------------------------------------------------------
  function setPost(id, frame, opts) {
    opts = opts || {};
    if (id === displayedId && (frame == null || frame === displayedFrame)) return;
    var post = byId[id];
    if (!post) {
      loadPostById(id, function (p) { setPost(id, frame, opts); });
      return;
    }
    displayedId = id;
    if (frame == null) {
      displayedFrame = -1;
    } else if (frame >= 0 && postHasFrames(post) && frame < post.frames.length) {
      displayedFrame = frame;
    } else {
      displayedFrame = -1;
    }
    if (frameEditorOpen) closeFrameEditor();
    frameEditorDirty = false;
    if (!opts.noHashChange) updateHash();
    zoomed = false;
    setMainImage(post);
    setPostInfo(post);
    markCurrentThumb();
    centerThumbs(indexOfPost(id));
    reexpandUnderCursor();
  }

  function imageWindow() {
    var h = window.innerHeight;
    if (thumbBarShown && browserEl.offsetHeight) h -= browserEl.offsetHeight;
    return { w: window.innerWidth, h: Math.max(0, h) };
  }

  function setMainImage(post) {
    blacklistOverrideIdKeep(post);
    var hidden = isBlacklisted(post) && post.id !== blacklistOverrideId;
    blacklistedEl.style.display = hidden ? "block" : "none";
    if (img) { img.remove(); img = null; }
    if (hidden || !post.sample_url) return;

    var src, iw, ih;
    var fObj = activeFrameObj(post);
    if (fObj && fObj.url) {
      src = fObj.url; iw = fObj.width || post.sample_width; ih = fObj.height || post.sample_height;
    } else if (zoomed && post.jpeg_url && post.jpeg_url !== post.sample_url) {
      src = post.jpeg_url; iw = post.jpeg_width; ih = post.jpeg_height;
    } else {
      src = post.sample_url; iw = post.sample_width; ih = post.sample_height;
    }
    var ext = fileExtension(post.file_url || "");
    if (!fObj && (ext === "MP4" || ext === "WEBM")) {
      img = document.createElement("video");
      img.className = "main-image";
      img.controls = true;
      img.loop = true;
      img.autoplay = true;
      img.muted = true;
      img.playsInline = true;
      if (post.sample_url || post.preview_url) {
        img.poster = post.sample_url || post.preview_url;
      }
      img.src = post.file_url;
    } else {
      img = document.createElement("img");
      img.className = "main-image";
      // Moebooru: pointer-events none so gestures reach the container
      img.style.pointerEvents = "none";
      img.src = src;
    }
    imageBox.appendChild(img);
    fitImage();
    updateZoomButtons();
  }

  function blacklistOverrideIdKeep(post) {
    // a new post clears the per-post blacklist override
    if (blacklistOverrideId != null && blacklistOverrideId !== post.id) {
      blacklistOverrideId = null;
    }
  }

  function fitImage() {
    if (!img) return;
    var post = byId[displayedId];
    if (!post) return;
    var win = imageWindow();
    var iw, ih;
    var fObj = activeFrameObj(post);
    if (fObj && fObj.width && fObj.height) {
      iw = fObj.width; ih = fObj.height;
    } else if (zoomed && post.jpeg_url && post.jpeg_url !== post.sample_url) {
      iw = post.jpeg_width; ih = post.jpeg_height;
    } else {
      iw = post.sample_width; ih = post.sample_height;
    }
    var x, y;
    if (!zoomed) {
      // fit to the viewport (Moebooru scale_and_position_image)
      var ratio = Math.min(win.w / iw, win.h / ih);
      var w = Math.round(iw * ratio), h = Math.round(ih * ratio);
      img.width = w; img.height = h;
      x = (win.w - w) / 2; y = (win.h - h) / 2;
    } else {
      // natural size, centered horizontally, top-aligned (Moebooru
      // aligns the larger version to the top)
      img.width = iw; img.height = ih;
      x = (win.w - iw) / 2; y = 0;
    }
    imageBox.style.left = Math.round(x) + "px";
    imageBox.style.top = Math.round(y) + "px";
    imageBox.style.width = img.width + "px";
    imageBox.style.height = img.height + "px";
    updateNavigator();
    if (frameEditorOpen) renderFrameOverlay();
  }

  // ------------------------------------------------------------------
  // Zoomed Image Navigator minimap (Moebooru .image-navigator)
  // ------------------------------------------------------------------
  function updateNavigator() {
    if (!navEl || !navImg || !navBox) return;
    var post = byId[displayedId];
    if (!zoomed || !img || !post) {
      navEl.style.display = "none";
      return;
    }
    var win = imageWindow();
    var iw = img.width || post.jpeg_width || post.width || 1;
    var ih = img.height || post.jpeg_height || post.height || 1;
    if (iw <= win.w && ih <= win.h) {
      navEl.style.display = "none";
      return;
    }
    var maxSide = 150;
    var scale = Math.min(maxSide / iw, maxSide / ih);
    var nw = Math.max(1, Math.round(iw * scale));
    var nh = Math.max(1, Math.round(ih * scale));
    var nextNavSrc = post.preview_url || post.sample_url || "";
    if (navImgSrc !== nextNavSrc) {
      navImgSrc = nextNavSrc;
      navImg.src = nextNavSrc;
    }
    navImg.width = nw;
    navImg.height = nh;
    navEl.style.width = nw + "px";
    navEl.style.height = nh + "px";
    navEl.style.display = "block";

    var curLeft = parseInt(imageBox.style.left, 10) || 0;
    var curTop = parseInt(imageBox.style.top, 10) || 0;
    var visLeft = clampNum(-curLeft * scale, 0, nw);
    var visTop = clampNum(-curTop * scale, 0, nh);
    var visRight = clampNum((win.w - curLeft) * scale, 0, nw);
    var visBottom = clampNum((win.h - curTop) * scale, 0, nh);
    navBox.style.left = Math.round(visLeft) + "px";
    navBox.style.top = Math.round(visTop) + "px";
    navBox.style.width = Math.max(6, Math.round(visRight - visLeft)) + "px";
    navBox.style.height = Math.max(6, Math.round(visBottom - visTop)) + "px";
  }

  if (navEl) {
    var navDragging = false;
    function panFromNavEvent(e) {
      if (!zoomed || !img) return;
      var r = navEl.getBoundingClientRect();
      var fx = clampNum((e.clientX - r.left) / Math.max(1, r.width), 0, 1);
      var fy = clampNum((e.clientY - r.top) / Math.max(1, r.height), 0, 1);
      var win = imageWindow();
      var w = img.width || imageBox.offsetWidth;
      var h = img.height || imageBox.offsetHeight;
      var targetLeft = win.w / 2 - fx * w;
      var targetTop = win.h / 2 - fy * h;
      var minX = Math.min(100, w), minY = Math.min(100, h);
      imageBox.style.left = Math.round(clampNum(targetLeft, minX - w, win.w - minX)) + "px";
      imageBox.style.top = Math.round(clampNum(targetTop, minY - h, win.h - minY)) + "px";
      updateNavigator();
    }
    navEl.addEventListener("mousedown", function (e) {
      if (e.button !== 0) return;
      e.preventDefault(); e.stopPropagation();
      navDragging = true;
      panFromNavEvent(e);
    });
    var navRaf = 0, navPendingEvent = null;
    document.addEventListener("mousemove", function (e) {
      if (!navDragging) return;
      e.preventDefault();
      navPendingEvent = e;
      if (!navRaf) {
        navRaf = requestAnimationFrame(function () {
          navRaf = 0;
          if (navDragging && navPendingEvent) panFromNavEvent(navPendingEvent);
        });
      }
    });
    document.addEventListener("mouseup", function () { navDragging = false; navPendingEvent = null; });
  }

  function updateZoomButtons() {
    var post = byId[displayedId];
    var canZoom = post && post.jpeg_url && post.jpeg_url !== post.sample_url;
    $(".zoom-icon-in").hidden = !(canZoom && !zoomed);
    $(".zoom-icon-out").hidden = !(canZoom && zoomed);
  }

  function toggleZoom() {
    var post = byId[displayedId];
    if (!post) return;
    if (!post.jpeg_url || post.jpeg_url === post.sample_url) return;
    zoomed = !zoomed;
    setMainImage(post);
  }

  $$(".toggle-zoom").forEach(function (btn) {
    btn.addEventListener("click", function (e) { e.preventDefault(); toggleZoom(); });
  });

  // Moebooru: double-clicking the image area toggles the thumb bar
  imageContainer.addEventListener("dblclick", function (e) {
    if (e.button) return;
    e.preventDefault();
    showThumbBar(!thumbBarShown);
  });

  // Dragging the image area (mouse AND touch). Moebooru does this with two
  // DragElements, both of which track mouse and touch — not one or the other:
  //   * SwipeHandler (touch devices) — a horizontal drag of more than 100px
  //     moves to the next (left) or previous (right) post, one direction per
  //     drag; a vertical drag of more than 100px is consumed without action.
  //   * WindowDragElementAbsolute (desktop) — while the larger (zoomed)
  //     version is showing, dragging pans the image, clamped so a slice of it
  //     always stays on screen.
  // youjo unifies the two: with the image fitted to the window (not zoomed) a
  // drag — mouse or touch — swipes to a neighbouring post; with the larger
  // version showing a drag pans it.
  var SWIPE_THRESHOLD = 100;
  var lastTouchTime = 0;  // ignore the mouse events a touch emulates
  var dragState = null;   // { x, y, left, top, zoomed, swipedH, swipedV, touchId }

  function clampNum(v, lo, hi) { return v < lo ? lo : (v > hi ? hi : v); }

  function _overBlacklist(el) {
    return el === blacklistedEl || !!(el && blacklistedEl.contains(el));
  }

  function dragStart(x, y, touchId) {
    dragState = {
      x: x, y: y,
      left: parseInt(imageBox.style.left, 10) || 0,
      top: parseInt(imageBox.style.top, 10) || 0,
      zoomed: zoomed,
      swipedH: false, swipedV: false,
      touchId: touchId
    };
  }

  function dragMove(x, y) {
    if (!dragState) return;
    var aX = x - dragState.x;
    var aY = y - dragState.y;
    if (dragState.zoomed) {
      // Pan the larger image (Moebooru WindowDragElementAbsolute), clamped so
      // at least 100px (or the whole image, if smaller) stays visible.
      var win = imageWindow();
      var w = imageBox.offsetWidth, h = imageBox.offsetHeight;
      var minX = Math.min(100, w), minY = Math.min(100, h);
      imageBox.style.left = Math.round(clampNum(dragState.left + aX, minX - w, win.w - minX)) + "px";
      imageBox.style.top = Math.round(clampNum(dragState.top + aY, minY - h, win.h - minY)) + "px";
      if (typeof updateNavigator === "function") updateNavigator();
    } else if (!dragState.swipedH && Math.abs(aX) > SWIPE_THRESHOLD) {
      // Moebooru: swipe:horizontal {right: aX > 0} -> prev: right
      nextPost(aX > 0);
      dragState.swipedH = true;
    } else if (!dragState.swipedV && Math.abs(aY) > SWIPE_THRESHOLD) {
      // vertical swipe: fired by Moebooru, no browser consumer
      dragState.swipedV = true;
    }
  }

  function dragEnd() { dragState = null; }

  // Mouse (Moebooru DragElement mousedown/mousemove/mouseup).
  imageContainer.addEventListener("mousedown", function (e) {
    if (e.button !== 0) return;
    if (Date.now() - lastTouchTime < 700) return;  // emulated by a touch
    if (_overBlacklist(e.target)) return;
    dragStart(e.pageX, e.pageY, null);
  });
  var dragRaf = 0, dragPendingX = 0, dragPendingY = 0;
  document.addEventListener("mousemove", function (e) {
    if (!dragState || dragState.touchId != null) return;
    e.preventDefault();  // no text selection / native drag mid-drag
    if (dragState.zoomed) {
      dragPendingX = e.pageX;
      dragPendingY = e.pageY;
      if (!dragRaf) {
        dragRaf = requestAnimationFrame(function () {
          dragRaf = 0;
          if (dragState && dragState.zoomed) dragMove(dragPendingX, dragPendingY);
        });
      }
    } else {
      dragMove(e.pageX, e.pageY);
    }
  });
  document.addEventListener("mouseup", function () {
    if (dragState && dragState.touchId == null) dragEnd();
  });
  imageContainer.addEventListener("dragstart", function (e) { e.preventDefault(); });
  imageContainer.addEventListener("selectstart", function (e) { e.preventDefault(); });

  // Touch (Moebooru DragElement touchstart/touchmove/touchend).
  imageContainer.addEventListener("touchstart", function (e) {
    if (e.touches.length !== 1) return;
    if (_overBlacklist(e.target)) return;
    lastTouchTime = Date.now();
    dragStart(e.touches[0].pageX, e.touches[0].pageY, e.touches[0].identifier);
  }, { passive: true });
  imageContainer.addEventListener("touchmove", function (e) {
    if (!dragState || dragState.touchId == null) return;
    var t = null;
    for (var i = 0; i < e.touches.length; i++) {
      if (e.touches[i].identifier === dragState.touchId) { t = e.touches[i]; break; }
    }
    if (!t) return;
    e.preventDefault();  // keep the page from scrolling mid-drag
    dragMove(t.pageX, t.pageY);
  }, { passive: false });
  imageContainer.addEventListener("touchend", function () {
    if (dragState) dragEnd();
  });
  imageContainer.addEventListener("touchcancel", function () {
    if (dragState) dragEnd();
  });

  // ------------------------------------------------------------------
  // Info panel (Moebooru BrowserView.set_post_info)
  // ------------------------------------------------------------------
  var RATING_NAMES = { s: "Safe", q: "Questionable", e: "Explicit" };

  function setPostInfo(post) {
    postInfoEl.style.display = thumbBarShown ? "block" : "none";
    $(".post-id").textContent = String(post.id);
    $(".post-id-link").href = "/post/" + post.id + "/";
    $(".posted-at").textContent = timeago(post.created_at);
    var by = $(".posted-by");
    if (post.creator_id != null) {
      by.href = "/user/" + post.author + "/";
      by.textContent = post.author;
    } else {
      by.href = "#";
      by.textContent = "Anonymous";
    }
    $(".post-dimensions").textContent = post.width + "x" + post.height;
    $(".post-rating").textContent = RATING_NAMES[post.rating] || post.rating;
    $(".post-hidden").style.display = post.is_shown_in_index ? "none" : "inline";

    // pools (Moebooru: "Post <seq> in <pool> (pool page)")
    var poolInfo = $(".pool-info");
    var poolFrag = document.createDocumentFragment();
    (poolPosts[post.id] || []).forEach(function (pp) {
      var pool = pools[pp.pool_id];
      if (!pool) return;
      var sequence = String(pp.sequence);
      if (/^[0-9]/.test(sequence)) sequence = "#" + sequence;
      var d = document.createElement("div");
      d.className = "pool-info";
      d.innerHTML = "Post " + esc(sequence) + " in " +
        "<a class='pool-link' href='#/pool:" + pp.pool_id + "'>" +
        esc(pool.name.replace(/_/g, " ")) + "</a> " +
        "(<a target='_blank' href='/pool/" + pp.pool_id + "/'>pool page</a>)";
      poolFrag.appendChild(d);
    });
    poolInfo.textContent = "";
    poolInfo.appendChild(poolFrag);

    // vote widget (members only; Moebooru standard-vote-widget star rendering)
    var widget = $(".vote-widget");
    widget.dataset.postId = String(post.id);
    var myScore = myVotes[post.id] || 0;
    widget.dataset.score = String(myScore);
    widget.hidden = !viewer.is_member;
    updateBrowseStars(myScore, null);
    $(".post-score").textContent = String(post.score);

    // frames (Moebooru PostFrames selector: Full + 1..N)
    var framesBox = $(".post-frames");
    var frameList = $(".post-frame-list");
    if (postHasFrames(post) && frameList) {
      framesBox.classList.remove("no-frames");
      frameList.textContent = "";
      function addFrameLink(label, frameIdx) {
        var a = document.createElement("a");
        a.className = "post-frame-link" + (displayedFrame === frameIdx ? " current-post-frame" : "");
        a.href = "#" + post.id + (frameIdx < 0 ? "-F" : "-" + frameIdx) + (tags ? "/" + encodeURIComponent(tags) : "");
        a.textContent = label;
        a.addEventListener("click", function (ev) {
          ev.preventDefault();
          setPost(post.id, frameIdx, {});
        });
        frameList.appendChild(a);
      }
      addFrameLink("Full", -1);
      post.frames.forEach(function (_, idx) { addFrameLink(String(idx + 1), idx); });
    } else if (framesBox) {
      framesBox.classList.add("no-frames");
    }

    // source, with Moebooru's pixiv special-casing
    var sourceBox = $(".post-source");
    if (post.source !== "") {
      sourceBox.style.display = "block";
      var text = post.source, url = null;
      var mOld = post.source.match(/^http:\/\/.*pixiv\.net\/(img\d+\/)?img\/([-\w]+)\/(\d+)(_.+)?\.\w+$/);
      var m = post.source.match(/^https?:\/\/.*(?:pixiv\.net|pximg\.net)\/img.*?(\d+)(_s|_m|(_big)?_p\d+)?\.\w+(\?\d+)?$/);
      if (mOld) {
        text = "pixiv #" + mOld[3] + " (" + mOld[2] + ")";
        url = "http://www.pixiv.net/member_illust.php?mode=medium&illust_id=" + mOld[3];
      } else if (m) {
        text = "pixiv #" + m[1];
        url = "http://www.pixiv.net/member_illust.php?mode=medium&illust_id=" + m[1];
      } else if (/^https?:\/\//i.test(post.source)) {
        text = text.replace(/^https?:\/\//i, "");
        if (text.substr(0, 4) === "www.") text = text.substr(4);
        if (text.length > 20) text = text.substr(0, 20) + "...";
        url = post.source;
      }
      var a = $("a", sourceBox), span = $("span", sourceBox);
      if (url != null) {
        a.style.display = ""; span.style.display = "none";
        a.href = url; a.textContent = text;
      } else {
        a.style.display = "none"; span.style.display = "";
        span.textContent = text;
      }
    } else {
      sourceBox.style.display = "none";
    }

    // downloads (Moebooru has_image/has_sample/has_jpeg logic)
    var hasImage = post.file_url != null && post.sample_url === post.file_url;
    var hasJpeg = post.jpeg_url != null && post.jpeg_url !== post.file_url;
    var hasSample = post.sample_url != null && post.sample_url !== post.file_url;
    $(".download-links").style.display =
      (hasImage || hasSample || hasJpeg) ? "block" : "none";
    var dlImage = $(".download-image");
    dlImage.style.display = hasImage ? "" : "none";
    if (hasImage) {
      dlImage.href = post.file_url;
      $(".download-image-desc").textContent =
        numberToHumanSize(post.file_size) + " " + fileExtension(post.file_url);
    }
    var dlJpeg = $(".download-jpeg");
    dlJpeg.style.display = hasSample ? "" : "none";
    if (hasSample) {
      var dlHref = hasJpeg ? post.jpeg_url : post.file_url;
      dlJpeg.href = dlHref;
      $(".download-jpeg-desc").textContent =
        numberToHumanSize(hasJpeg ? post.jpeg_file_size : post.file_size) + " " + fileExtension(dlHref);
    }
    var dlPng = $(".download-png");
    dlPng.style.display = hasJpeg ? "" : "none";
    if (hasJpeg) {
      dlPng.href = post.file_url;
      $(".download-png-desc").textContent =
        numberToHumanSize(post.file_size) + " " + fileExtension(post.file_url);
    }

    // parent / children (clicks are client-side; hrefs stay shareable)
    var parentEl = $(".parent-post");
    parentEl.style.display = post.parent_id != null ? "block" : "none";
    if (post.parent_id != null) {
      var pa = $("a.parent-link", parentEl) || $("a", parentEl);
      pa.href = "#" + post.parent_id + (tags != null ? "/" + encodeURIComponent(tags) : "");
      pa.onclick = function (e) {
        e.preventDefault();
        setPost(post.parent_id, -1, {});
      };
      var repBtn = $(".reparent-button", parentEl);
      if (repBtn) repBtn.hidden = !(viewer.is_member && (viewer.level || 0) >= 33);
    }
    var childEl = $(".child-posts");
    childEl.style.display = post.has_children ? "block" : "none";
    if (post.has_children) {
      var ca = $("a", childEl);
      ca.href = "#/parent:" + post.id;
      ca.onclick = function (e) {
        e.preventDefault();
        performSearch("parent:" + post.id, "center-on-current");
      };
    }

    // status boxes
    var fd = post.flag_detail || null;
    var del = $(".status-deleted");
    del.style.display = post.status === "deleted" ? "block" : "none";
    if (post.status === "deleted" && fd) {
      $(".by-container", del).style.display = fd.user_id != null ? "inline" : "none";
      $(".by", del).textContent = fd.flagged_by || "";
      $(".by", del).href = fd.flagged_by ? "/user/" + encodeURIComponent(fd.flagged_by) + "/" : "#";
      $(".reason", del).textContent = fd.reason || "";
    }
    var pend = $(".status-pending");
    pend.style.display = post.status === "pending" ? "block" : "none";
    $(".pending-reason-box", pend).style.display = (fd && fd.reason) ? "inline" : "none";
    if (fd && fd.reason) $(".pending-reason", pend).textContent = fd.reason;
    var flag = $(".flagged-info");
    flag.style.display = post.status === "flagged" ? "block" : "none";
    if (post.status === "flagged" && fd) {
      $(".flagged-by-box", flag).style.display = fd.user_id != null ? "inline" : "none";
      $(".by", flag).textContent = fd.flagged_by || "";
      $(".by", flag).href = fd.flagged_by ? "/user/" + encodeURIComponent(fd.flagged_by) + "/" : "#";
      $(".reason", flag).textContent = fd.reason || "";
    }
    var heldBox = $(".status-held");
    heldBox.style.display = post.is_held ? "block" : "none";
    var actBtn = $(".activate-button", heldBox);
    if (actBtn) {
      var canActivate = !!(
        post.is_held
        && viewer.is_member
        && (viewer.is_mod || (viewer.user_id != null && post.creator_id === viewer.user_id))
      );
      actBtn.hidden = !canActivate;
    }

    // action toolbar visibility (Edit / Approve / Flag / Delete / Undelete)
    var editToggle = $(".show-tag-edit", postInfoEl);
    var approveBtn = $(".approve-button", postInfoEl);
    var flagBtn = $(".flag-button", postInfoEl);
    var deleteBtn = $(".delete-button", postInfoEl);
    var undeleteBtn = $(".undelete-button", postInfoEl);
    var isJanitor = !!(viewer.is_member && (viewer.level || 0) >= 35);
    if (editToggle) editToggle.hidden = !(viewer.is_member && (post.status !== "deleted" || viewer.is_mod));
    if (approveBtn) {
      var canApprove = isJanitor && (post.status === "pending" || post.status === "flagged");
      approveBtn.hidden = !canApprove;
      approveBtn.textContent = post.status === "flagged" ? "Unflag" : "Approve";
    }
    if (flagBtn) flagBtn.hidden = !(viewer.is_member && post.status === "active");
    if (deleteBtn) deleteBtn.hidden = !(viewer.is_mod && post.status !== "deleted");
    if (undeleteBtn) undeleteBtn.hidden = !(isJanitor && post.status === "deleted");
    if (editForm && !editOpen) editForm.style.display = "none";
    if (editOpen) populateEditForm(post);

    // tags, typed and clickable (Moebooru tag links -> perform-search)
    var tagSpan = $(".post-tags");
    var tagFrag = document.createDocumentFragment();
    post.tags.split(/\s+/).forEach(function (t) {
      if (t === "") return;
      var type = tagTypes[t] || "general";
      var span = document.createElement("span");
      span.className = "tag-type-" + type;
      var a = document.createElement("a");
      a.className = "post-tag tag-type-" + type;
      a.dataset.tag = t;
      a.href = "#/" + encodeURIComponent(t);
      a.textContent = t;
      span.appendChild(document.createTextNode(" "));
      span.appendChild(a);
      tagFrag.appendChild(span);
    });
    tagSpan.textContent = "";
    tagSpan.appendChild(tagFrag);
  }

  // Delegated click handlers for dynamic pool/tag links inside .post-info
  // (bound once instead of allocating 40+ closures on every post navigation).
  var poolInfoDeleg = $(".pool-info", postInfoEl);
  if (poolInfoDeleg) {
    poolInfoDeleg.addEventListener("click", function (e) {
      var a = e.target && e.target.closest ? e.target.closest("a.pool-link") : null;
      if (!a) return;
      e.preventDefault();
      var m = a.hash.match(/pool:(\d+)/);
      if (m) performSearch("pool:" + m[1], "center-on-current");
    });
  }
  var tagSpanDeleg = $(".post-tags", postInfoEl);
  if (tagSpanDeleg) {
    tagSpanDeleg.addEventListener("click", function (e) {
      var a = e.target && e.target.closest ? e.target.closest("a.post-tag") : null;
      if (!a) return;
      e.preventDefault();
      var rawTag = a.dataset.tag || decodeURIComponent(a.hash.replace(/^#\/?/, ""));
      performSearch(rawTag, "center-on-first");
    });
  }

  // ------------------------------------------------------------------
  // Voting (youjo /post/<id>/vote/ — same as the post page widget)
  // ------------------------------------------------------------------
  function voteCsrf() {
    var m = document.cookie.match(/(?:^|; )csrftoken=([^;]*)/);
    if (!m) return "";
    var raw = m[1];
    if (raw.length >= 2 && raw.charAt(0) === '"' && raw.charAt(raw.length - 1) === '"') {
      raw = raw.slice(1, -1).replace(/\\(.)/g, "$1");
    }
    try { return decodeURIComponent(raw); } catch (_) { return raw; }
  }
  function castVote(postId, score) {
    var params = new URLSearchParams();
    params.append("score", String(score));
    return fetch("/post/" + postId + "/vote/", {
      method: "POST",
      credentials: "same-origin",
      headers: {
        "Content-Type": "application/x-www-form-urlencoded;charset=UTF-8",
        "X-CSRFToken": voteCsrf(),
        "X-Requested-With": "XMLHttpRequest"
      },
      body: params
    }).then(function (r) {
      if (!r.ok) { notice("Couldn't vote"); return null; }
      return r.json();
    }).then(function (resp) {
      if (!resp) return;
      var post = byId[postId];
      if (!post) return;
      if (resp.posts && resp.posts[0] && resp.posts[0].score != null) {
        post.score = resp.posts[0].score;
      } else if (resp.post_score != null) {
        post.score = resp.post_score;
      }
      myVotes[post.id] = resp.score != null ? resp.score : score;
      if (post.id === displayedId) setPostInfo(post);
    }).catch(function () { notice("Couldn't vote"); });
  }
  var VOTE_LABELS = { 0: "Remove vote", 1: "Good", 2: "Great", 3: "Favorite" };
  function updateBrowseStars(score, hoverStar) {
    var widget = $(".vote-widget");
    if (!widget) return;
    var active = hoverStar != null ? hoverStar : score;
    $$(".js-vote", widget).forEach(function (b) {
      var s = parseInt(b.dataset.star, 10);
      if (s === 0) {
        b.style.display = score > 0 ? "" : "none";
        return;
      }
      var lit = s <= active;
      b.textContent = lit ? "\u2605" : "\u2606";
      b.classList.toggle("active", s === score && score !== 0);
      b.classList.toggle("star-on", lit);
      b.classList.toggle("star-off", !lit);
    });
    var desc = $(".vote-desc", postInfoEl);
    if (desc) desc.textContent = hoverStar != null ? (VOTE_LABELS[hoverStar] || "") : "";
  }

  $(".vote-widget").addEventListener("mouseover", function (e) {
    var btn = e.target.closest(".js-vote");
    if (!btn || !viewer.is_member || displayedId == null) return;
    updateBrowseStars(myVotes[displayedId] || 0, parseInt(btn.dataset.star, 10));
  });
  $(".vote-widget").addEventListener("mouseleave", function () {
    if (displayedId == null) return;
    updateBrowseStars(myVotes[displayedId] || 0, null);
  });
  $(".vote-widget").addEventListener("click", function (e) {
    var btn = e.target.closest(".js-vote");
    if (!btn || !viewer.is_member || displayedId == null) return;
    castVote(displayedId, parseInt(btn.dataset.star, 10));
  });

  // ------------------------------------------------------------------
  // Inline Post Edit & Moderation Actions inside .post-info
  // ------------------------------------------------------------------
  function populateEditForm(post) {
    if (!editForm || !post) return;
    $("#browse-edit-tags", editForm).value = post.tags ? (post.tags + " ") : "";
    $("#browse-edit-parent", editForm).value = post.parent_id != null ? String(post.parent_id) : "";
    $("#browse-edit-source", editForm).value = post.source || "";
    $("#browse-edit-shown", editForm).checked = !!post.is_shown_in_index;
    var lockControls = $(".browse-lock-controls", editForm);
    var isPriv = !!viewer.is_privileged;
    if (lockControls) {
      lockControls.hidden = !isPriv;
      if (isPriv) {
        var nl = $("#browse-edit-note-locked", editForm);
        var rl = $("#browse-edit-rating-locked", editForm);
        if (nl) nl.checked = !!post.is_note_locked;
        if (rl) rl.checked = !!post.is_rating_locked;
      }
    }
    var editFramesBtn = $(".edit-frames-button", editForm);
    if (editFramesBtn) editFramesBtn.hidden = !isPriv;
    $$('input[name="rating"]', editForm).forEach(function (r) {
      r.checked = r.value === String(post.rating || "q").charAt(0).toLowerCase();
    });
  }

  function formatDraftFrames(draft) {
    return draft.map(function (f) {
      return Math.round(f.source_left) + "x" + Math.round(f.source_top) + "," +
        Math.round(f.source_width) + "x" + Math.round(f.source_height);
    }).join(";");
  }

  function renderFrameOverlay() {
    if (!frameOverlay || !frameEditorOpen || !img) return;
    var post = byId[displayedId];
    if (!post || !post.width || !post.height) return;
    frameOverlay.style.display = "block";
    frameOverlay.textContent = "";
    var sx = img.width / post.width;
    var sy = img.height / post.height;
    frameEditorDraft.forEach(function (f, idx) {
      var rect = document.createElement("div");
      rect.className = "frame-editor-rect" + (idx === frameEditorActiveIdx ? " active" : "");
      rect.style.left = Math.round(f.source_left * sx) + "px";
      rect.style.top = Math.round(f.source_top * sy) + "px";
      rect.style.width = Math.max(4, Math.round(f.source_width * sx)) + "px";
      rect.style.height = Math.max(4, Math.round(f.source_height * sy)) + "px";
      var lbl = document.createElement("span");
      lbl.className = "frame-editor-rect-label";
      lbl.textContent = String(idx + 1);
      rect.appendChild(lbl);
      rect.addEventListener("mousedown", function (ev) {
        ev.stopPropagation();
        frameEditorActiveIdx = idx;
        renderFrameTable();
        renderFrameOverlay();
      });
      frameOverlay.appendChild(rect);
    });
  }

  function renderFrameTable() {
    if (!frameEditorEl) return;
    var tbody = $("tbody", frameEditorEl);
    if (!tbody) return;
    tbody.textContent = "";
    frameEditorDraft.forEach(function (f, idx) {
      var tr = document.createElement("tr");
      tr.className = "frame-row" + (idx === frameEditorActiveIdx ? " active-row" : "");
      var tdNum = document.createElement("td");
      tdNum.textContent = String(idx + 1);
      tr.appendChild(tdNum);
      ["source_left", "source_top", "source_width", "source_height"].forEach(function (key) {
        var td = document.createElement("td");
        var inp = document.createElement("input");
        inp.type = "number";
        inp.min = "0";
        inp.value = String(f[key]);
        inp.addEventListener("focus", function () {
          frameEditorActiveIdx = idx;
          renderFrameOverlay();
        });
        inp.addEventListener("change", function () {
          var v = parseInt(inp.value, 10);
          if (!isNaN(v) && v >= 0) {
            f[key] = v;
            frameEditorDirty = true;
            renderFrameOverlay();
          }
        });
        td.appendChild(inp);
        tr.appendChild(td);
      });
      var tdAct = document.createElement("td");
      var up = document.createElement("button");
      up.type = "button"; up.className = "frame-btn"; up.textContent = "↑"; up.title = "Move up";
      up.addEventListener("click", function () {
        if (idx <= 0) return;
        var tmp = frameEditorDraft[idx - 1];
        frameEditorDraft[idx - 1] = frameEditorDraft[idx];
        frameEditorDraft[idx] = tmp;
        frameEditorActiveIdx = idx - 1;
        frameEditorDirty = true;
        renderFrameTable(); renderFrameOverlay();
      });
      var dn = document.createElement("button");
      dn.type = "button"; dn.className = "frame-btn"; dn.textContent = "↓"; dn.title = "Move down";
      dn.addEventListener("click", function () {
        if (idx >= frameEditorDraft.length - 1) return;
        var tmp = frameEditorDraft[idx + 1];
        frameEditorDraft[idx + 1] = frameEditorDraft[idx];
        frameEditorDraft[idx] = tmp;
        frameEditorActiveIdx = idx + 1;
        frameEditorDirty = true;
        renderFrameTable(); renderFrameOverlay();
      });
      var del = document.createElement("button");
      del.type = "button"; del.className = "frame-btn"; del.textContent = "×"; del.title = "Remove";
      del.addEventListener("click", function () {
        frameEditorDraft.splice(idx, 1);
        frameEditorActiveIdx = Math.min(frameEditorActiveIdx, frameEditorDraft.length - 1);
        frameEditorDirty = true;
        renderFrameTable(); renderFrameOverlay();
      });
      tdAct.appendChild(up); tdAct.appendChild(dn); tdAct.appendChild(del);
      tr.appendChild(tdAct);
      tbody.appendChild(tr);
    });
  }

  function openFrameEditor() {
    var post = byId[displayedId];
    if (!post || !frameEditorEl) return;
    if (displayedFrame >= 0) {
      displayedFrame = -1;
      setMainImage(post);
    }
    var srcList = (post.frames_pending && post.frames_pending.length) ? post.frames_pending : (post.frames || []);
    frameEditorDraft = srcList.map(function (f) {
      return {
        source_left: f.source_left || 0,
        source_top: f.source_top || 0,
        source_width: f.source_width || 0,
        source_height: f.source_height || 0
      };
    });
    frameEditorActiveIdx = frameEditorDraft.length ? 0 : -1;
    frameEditorOpen = true;
    frameEditorDirty = false;
    frameEditorEl.style.display = "block";
    renderFrameTable();
    renderFrameOverlay();
  }

  function closeFrameEditor() {
    frameEditorOpen = false;
    if (frameEditorEl) frameEditorEl.style.display = "none";
    if (frameOverlay) {
      frameOverlay.style.display = "none";
      frameOverlay.textContent = "";
    }
  }

  if (frameOverlay) {
    frameOverlay.addEventListener("mousedown", function (ev) {
      if (!frameEditorOpen || ev.button !== 0 || !img) return;
      var post = byId[displayedId];
      if (!post || !post.width || !post.height) return;
      ev.preventDefault(); ev.stopPropagation();
      var r = frameOverlay.getBoundingClientRect();
      frameDragStart = { x: ev.clientX - r.left, y: ev.clientY - r.top, rect: r };
      frameDragEl = document.createElement("div");
      frameDragEl.className = "frame-editor-rect active";
      frameDragEl.style.left = frameDragStart.x + "px";
      frameDragEl.style.top = frameDragStart.y + "px";
      frameOverlay.appendChild(frameDragEl);
    });
    window.addEventListener("mousemove", function (ev) {
      if (!frameDragStart || !frameDragEl) return;
      var curX = Math.max(0, Math.min(frameDragStart.rect.width, ev.clientX - frameDragStart.rect.left));
      var curY = Math.max(0, Math.min(frameDragStart.rect.height, ev.clientY - frameDragStart.rect.top));
      var x0 = Math.min(frameDragStart.x, curX), y0 = Math.min(frameDragStart.y, curY);
      frameDragEl.style.left = Math.round(x0) + "px";
      frameDragEl.style.top = Math.round(y0) + "px";
      frameDragEl.style.width = Math.max(1, Math.round(Math.abs(curX - frameDragStart.x))) + "px";
      frameDragEl.style.height = Math.max(1, Math.round(Math.abs(curY - frameDragStart.y))) + "px";
    });
    window.addEventListener("mouseup", function (ev) {
      if (!frameDragStart || !frameDragEl) return;
      var post = byId[displayedId];
      var r = frameDragStart.rect;
      var curX = Math.max(0, Math.min(r.width, ev.clientX - r.left));
      var curY = Math.max(0, Math.min(r.height, ev.clientY - r.top));
      var x0 = Math.min(frameDragStart.x, curX), y0 = Math.min(frameDragStart.y, curY);
      var wPx = Math.abs(curX - frameDragStart.x), hPx = Math.abs(curY - frameDragStart.y);
      frameDragEl.remove();
      frameDragEl = null;
      frameDragStart = null;
      if (post && wPx >= 8 && hPx >= 8 && r.width > 0 && r.height > 0) {
        var sx = post.width / r.width, sy = post.height / r.height;
        frameEditorDraft.push({
          source_left: Math.round(x0 * sx),
          source_top: Math.round(y0 * sy),
          source_width: Math.max(1, Math.round(wPx * sx)),
          source_height: Math.max(1, Math.round(hPx * sy))
        });
        frameEditorActiveIdx = frameEditorDraft.length - 1;
        frameEditorDirty = true;
        renderFrameTable();
        renderFrameOverlay();
      }
    });
  }

  var editFramesBtnEl = $(".edit-frames-button", postInfoEl);
  if (editFramesBtnEl) {
    editFramesBtnEl.addEventListener("click", function () {
      if (frameEditorOpen) closeFrameEditor();
      else openFrameEditor();
    });
  }
  var addFrameBtnEl = $(".frame-editor-add", postInfoEl);
  if (addFrameBtnEl) {
    addFrameBtnEl.addEventListener("click", function () {
      var post = byId[displayedId];
      if (!post) return;
      var fw = Math.max(1, Math.round((post.width || 100) / 2));
      var fh = Math.max(1, Math.round((post.height || 100) / 2));
      frameEditorDraft.push({ source_left: 0, source_top: 0, source_width: fw, source_height: fh });
      frameEditorActiveIdx = frameEditorDraft.length - 1;
      frameEditorDirty = true;
      renderFrameTable();
      renderFrameOverlay();
    });
  }

  function setEditOpen(open) {
    if (!editForm || !viewer.is_member) return;
    editOpen = !!open;
    editForm.style.display = editOpen ? "block" : "none";
    if (!editOpen) {
      frameEditorDirty = false;
      closeFrameEditor();
    }
    if (editOpen && byId[displayedId]) {
      populateEditForm(byId[displayedId]);
      $("#browse-edit-tags", editForm).focus();
    }
  }

  var showEditLink = $(".show-tag-edit", postInfoEl);
  if (showEditLink) {
    showEditLink.addEventListener("click", function (e) {
      e.preventDefault();
      setEditOpen(!editOpen);
    });
  }
  var cancelEditBtn = $(".cancel-tag-edit", postInfoEl);
  if (cancelEditBtn) {
    cancelEditBtn.addEventListener("click", function () { setEditOpen(false); });
  }
  if (editForm) {
    editForm.addEventListener("submit", function (e) {
      e.preventDefault();
      if (displayedId == null) return;
      var pid = displayedId;
      var body = new URLSearchParams();
      body.append("post[" + pid + "][tags]", $("#browse-edit-tags", editForm).value);
      body.append("post[" + pid + "][parent_id]", $("#browse-edit-parent", editForm).value.trim());
      body.append("post[" + pid + "][source]", $("#browse-edit-source", editForm).value.trim());
      body.append("post[" + pid + "][is_shown_in_index]", $("#browse-edit-shown", editForm).checked ? "1" : "0");
      var selRating = $('input[name="rating"]:checked', editForm);
      if (selRating) body.append("post[" + pid + "][rating]", selRating.value);
      var isPriv = !!viewer.is_privileged;
      if (isPriv) {
        var nl = $("#browse-edit-note-locked", editForm);
        var rl = $("#browse-edit-rating-locked", editForm);
        if (nl) body.append("post[" + pid + "][is_note_locked]", nl.checked ? "1" : "0");
        if (rl) body.append("post[" + pid + "][is_rating_locked]", rl.checked ? "1" : "0");
        if (frameEditorOpen || frameEditorDirty) {
          body.append("post[" + pid + "][frames_pending_string]", formatDraftFrames(frameEditorDraft));
        }
      }

      fetch("/post/update_batch.json", {
        method: "POST",
        credentials: "same-origin",
        headers: {
          "X-CSRFToken": voteCsrf(),
          "Accept": "application/json",
          "X-Requested-With": "XMLHttpRequest"
        },
        body: body
      }).then(function (r) {
        if (!r.ok) throw new Error("HTTP " + r.status);
        return r.json();
      }).then(function (resp) {
        if (resp && resp.tags) Object.assign(tagTypes, resp.tags);
        if (resp && resp.posts) {
          resp.posts.forEach(function (p) {
            byId[p.id] = p;
            var li = indexOfPost(p.id);
            if (li >= 0) posts[li] = p;
          });
        }
        frameEditorDirty = false;
        closeFrameEditor();
        setEditOpen(false);
        if (byId[pid]) {
          setMainImage(byId[pid]);
          setPostInfo(byId[pid]);
        }
        notice("Post #" + pid + " saved");
      }).catch(function () { notice("Failed to save changes"); });
    });
  }

  function postAction(url, bodyParams, okMsg) {
    return fetch(url, {
      method: "POST",
      credentials: "same-origin",
      headers: {
        "X-CSRFToken": voteCsrf(),
        "Accept": "application/json",
        "X-Requested-With": "XMLHttpRequest"
      },
      body: bodyParams || undefined
    }).then(function (r) {
      if (!r.ok) throw new Error("HTTP " + r.status);
      return r.json().catch(function () { return { success: true }; });
    }).then(function () {
      notice(okMsg);
      if (displayedId != null) {
        loadPostById(displayedId, function (fresh) {
          setMainImage(fresh);
          setPostInfo(fresh);
        });
      }
    }).catch(function () { notice("Action failed"); });
  }

  var approveBtnEl = $(".approve-button", postInfoEl);
  if (approveBtnEl) {
    approveBtnEl.addEventListener("click", function () {
      if (displayedId == null) return;
      postAction("/post/" + displayedId + "/approve/", null, "Post #" + displayedId + " approved");
    });
  }
  var flagBtnEl = $(".flag-button", postInfoEl);
  if (flagBtnEl) {
    flagBtnEl.addEventListener("click", function () {
      if (displayedId == null) return;
      var reason = window.prompt("Enter a reason for flagging post #" + displayedId + ":");
      if (!reason) return;
      var fd = new URLSearchParams(); fd.append("reason", reason);
      postAction("/post/" + displayedId + "/flag/", fd, "Post #" + displayedId + " flagged");
    });
  }
  var deleteBtnEl = $(".delete-button", postInfoEl);
  if (deleteBtnEl) {
    deleteBtnEl.addEventListener("click", function () {
      if (displayedId == null) return;
      var reason = window.prompt("Enter a reason for deleting post #" + displayedId + ":");
      if (reason === null) return;
      var fd = new URLSearchParams(); fd.append("reason", reason);
      postAction("/post/" + displayedId + "/delete/", fd, "Post #" + displayedId + " deleted");
    });
  }
  var undeleteBtnEl = $(".undelete-button", postInfoEl);
  if (undeleteBtnEl) {
    undeleteBtnEl.addEventListener("click", function () {
      if (displayedId == null) return;
      postAction("/post/" + displayedId + "/undelete/", null, "Post #" + displayedId + " restored");
    });
  }
  var reparentBtnEl = $(".reparent-button", postInfoEl);
  if (reparentBtnEl) {
    reparentBtnEl.addEventListener("click", function () {
      if (displayedId == null) return;
      if (!window.confirm("Make post #" + displayedId + " the parent?")) return;
      postAction("/post/" + displayedId + "/reparent/", null, "Parent updated");
    });
  }
  var activateBtnEl = $(".activate-button", postInfoEl);
  if (activateBtnEl) {
    activateBtnEl.addEventListener("click", function () {
      if (displayedId == null) return;
      var fd = new URLSearchParams();
      fd.append("post_ids[]", String(displayedId));
      postAction("/post/activate.json", fd, "Post #" + displayedId + " activated");
    });
  }

  // ------------------------------------------------------------------
  // Navigation (Moebooru ThumbnailView.show_next_post)
  // ------------------------------------------------------------------
  function nextPost(prev) {
    if (!posts.length) return;
    var idx = indexOfPost(displayedId);
    if (idx < 0) idx = 0;
    var n = (idx + (prev ? -1 : 1) + posts.length) % posts.length;
    if (n === idx) return;
    // Moebooru wrap detection (after the modulo)
    var wrapped = (prev && n > idx) || (!prev && n < idx);
    if (wrapped && !thumbBarShown) {
      notice(prev ? "Continued from the end" : "Starting over from the beginning");
    }
    setPost(posts[n].id, -1, {});
  }

  function needMorePosts() {
    // Moebooru PostLoader.need_more_post_data: the strip extends at most
    // once per search (100 -> 1000 posts of the same query).
    if (!canExtend || extending || extendedThisSearch || !posts.length) return;
    search(tags, { extending: true, mode: "center-on-current" });
  }

  function performSearch(newTags, mode) {
    if (mode == null) mode = "jump-to-first";
    search(newTags, { mode: mode });
  }

  // ------------------------------------------------------------------
  // Tag form (Moebooru browse.html.erb tags-form)
  // ------------------------------------------------------------------
  $(".tags-form").addEventListener("submit", function (e) {
    e.preventDefault();
    tagsInput.blur();
    performSearch(tagsInput.value, "jump-to-first");
  });

  // Moebooru viewer:focus-tag-box
  function focusTagBox() {
    showThumbBar(true);
    tagsInput.focus();
    tagsInput.select();
  }

  // blacklist overlay: single click does nothing, double-click shows
  // just this post (Moebooru blacklist_override_post_id)
  $(".show-blacklisted").addEventListener("click", function (e) {
    e.preventDefault();
  });
  $(".show-blacklisted").addEventListener("dblclick", function (e) {
    e.preventDefault();
    var post = byId[displayedId];
    if (!post) return;
    blacklistOverrideId = post.id;
    setMainImage(post);
  });

  // ------------------------------------------------------------------
  // Keys (Moebooru InputHandler)
  // ------------------------------------------------------------------
  var HELP_TEXT =
    "A / PageUp     previous post\n" +
    "S / PageDown   next post\n" +
    "1 / 2 / 3      vote 1 / 2 / 3\n" +
    "`              remove vote\n" +
    "E              edit post\n" +
    "F              tag search box\n" +
    "V              toggle larger image\n" +
    "Space          thumbnail bar\n" +
    "Left / Right   scroll thumbnails\n" +
    "double-click   thumbnail bar\n" +
    "Esc            blur / close edit & help\n" +
    "?              this help";

  document.addEventListener("keydown", function (e) {
    if (e.altKey || e.ctrlKey || e.metaKey) return;
    if (e.shiftKey && e.key !== "?") return;
    var target = e.target;
    var inField = target && (target.tagName === "INPUT" || target.tagName === "TEXTAREA");
    if (e.key === "Escape") {
      if (editOpen) {
        setEditOpen(false);
        e.preventDefault();
        return;
      }
      if (helpEl.style.display === "block") {
        helpEl.style.display = "none";
        e.preventDefault();
        return;
      }
      if (inField) { target.blur(); e.preventDefault(); }
      return;
    }
    if (inField) return;
    switch (e.key) {
      case "e": case "E":
        if (viewer.is_member && displayedId != null) {
          showThumbBar(true);
          setEditOpen(!editOpen);
          e.preventDefault();
        }
        break;
      case "?":
        helpEl.textContent = HELP_TEXT;
        helpEl.style.display = "block";
        e.preventDefault();
        break;
      case " ":
        showThumbBar(!thumbBarShown);
        e.preventDefault();
        break;
      case "1": case "2": case "3":
        if (viewer.is_member && displayedId != null) {
          castVote(displayedId, parseInt(e.key, 10));
          e.preventDefault();
        }
        break;
      case "`":
        if (viewer.is_member && displayedId != null) {
          castVote(displayedId, 0);
          e.preventDefault();
        }
        break;
      case "a": case "A": case "PageUp":
        nextPost(true);
        e.preventDefault();
        break;
      case "s": case "S": case "PageDown":
        nextPost(false);
        e.preventDefault();
        break;
      case "f": case "F":
        focusTagBox();
        e.preventDefault();
        break;
      case "v": case "V":
        toggleZoom();
        e.preventDefault();
        break;
      case "ArrowLeft":
        scrollThumbs(-1);  // Moebooru KEY_LEFT: viewer:scroll — one thumb
        e.preventDefault();
        break;
      case "ArrowRight":
        scrollThumbs(1);   // Moebooru KEY_RIGHT: viewer:scroll — one thumb
        e.preventDefault();
        break;
    }
  });

  var resizeRaf = 0;
  window.addEventListener("resize", function () {
    if (resizeRaf) return;
    resizeRaf = requestAnimationFrame(function () {
      resizeRaf = 0;
      fitImage();
      // Moebooru window_resize_event: re-centre the strip for the new width
      // and re-resolve the hover preview under the cursor.
      if (thumbBarShown) {
        centerThumbs(centeredIdx);
        reexpandUnderCursor();
      }
    });
  });

  // Back/forward and manual hash edits (Moebooru UrlHash observers)
  window.addEventListener("hashchange", function () {
    var h = parseHash();
    if (h.tags !== tags) {
      if (h.tags != null) {
        search(h.tags, { mode: "center-on-current" });
      } else {
        // back to a post-only URL: drop the search, hide the bar
        tags = null;
        posts = [];
        renderThumbs();
        showThumbBar(false);
      }
      return;
    }
    if (h.id != null && (h.id !== displayedId || (h.frame != null && h.frame !== displayedFrame))) {
      setPost(h.id, h.frame, { noHashChange: true });
    }
  });

  // ------------------------------------------------------------------
  // Startup (Moebooru initialize_browser + PostLoader)
  // ------------------------------------------------------------------
  function start() {
    showThumbBar(true);
    var h = parseHash();
    if (h.id != null) {
      // display the post; run the search after, so the completed search
      // writes the final hash (id + tags) as a single history entry
      loadPostById(h.id, function () {
        setPost(h.id, h.frame, { noHashChange: h.tags != null });
        if (h.tags != null) {
          search(h.tags, { mode: "center-on-current" });
        } else {
          showThumbBar(false);  // post-only URL: no search, no bar
        }
      });
    } else if (h.tags != null) {
      performSearch(h.tags, "jump-to-first");
    } else {
      // Moebooru: no hash -> tags "" -> latest posts
      performSearch("", "jump-to-first");
    }
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", start);
  } else {
    start();
  }
})();
