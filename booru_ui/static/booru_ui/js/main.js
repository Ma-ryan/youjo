// youjo — vanilla-JS port of the Moebooru behaviours the UI needs:
//   * p / n keyset page navigation (index)
//   * PostShowTabs (Edit | Respond) with show_defaults_to_edit cookie
//   * notes manager (Moebooru NotesManager + Note): boxes over the image,
//     hover body, click-to-edit, drag/resize, add/remove/save via /note/update/
//   * resized-notice "Hide this message" (hide_resized_notice cookie)
//   * related-tags / artists / characters / copyrights links
(function () {
  "use strict";

  function $(sel, root) { return (root || document).querySelector(sel); }
  function $$(sel, root) { return Array.prototype.slice.call((root || document).querySelectorAll(sel)); }

  function getCookie(name) {
    var m = document.cookie.match(new RegExp("(?:^|; )" + name + "=([^;]*)"));
    if (!m) return null;
    var raw = m[1];
    // Strip RFC 6265 quotes that Python's http.cookies adds around empty or
    // space-containing cookie values (e.g. my_tags="", recent_tags="a b").
    if (raw.length >= 2 && raw.charAt(0) === '"' && raw.charAt(raw.length - 1) === '"') {
      raw = raw.slice(1, -1).replace(/\\(.)/g, "$1");
    }
    try { return decodeURIComponent(raw); } catch (_) { return raw; }
  }
  function setCookie(name, value) {
    var secure = location.protocol === "https:" ? "; Secure" : "";
    document.cookie = name + "=" + encodeURIComponent(value) + "; path=/; max-age=31536000; SameSite=Lax" + secure;
  }

  // Delegated confirmation prompt for forms carrying data-confirm="...".
  document.addEventListener("submit", function (e) {
    var form = e.target;
    if (!form || !form.getAttribute) return;
    var msg = form.getAttribute("data-confirm");
    if (msg && !window.confirm(msg)) {
      e.preventDefault();
    }
  });

  // ------------------------------------------------------------------
  // Notes manager — vanilla port of Moebooru NotesManager + Note
  // (app/javascript/src/classes/notes_manager.js + note.js), plus
  // Moebooru.dragElement (moebooru.js): mousedown-dragging the image
  // scrolls the page.
  //
  // Geometry: the server renders each note box in FULL-SIZE image pixels
  // (inline width/height/top/left); ratio() = displayed image width /
  // large_width; adjustScale() rescales the box to the displayed size and
  // every drag/resize converts back to full-size px for the save.
  // Protocol: POST /note/update/ {id, note[x], note[y], note[width],
  // note[height], note[body][, note[post_id]]}; new notes use the
  // client's negative id; {is_active: 0} is the soft remove.
  // ------------------------------------------------------------------
  var noteNoticeTimer = null;
  function noteNotice(msg) {
    // Moebooru Notice#show: the floating #notice-container, auto-hides
    // after 5 seconds.
    var container = document.getElementById("notice-container");
    var el = document.getElementById("notice");
    if (!container || !el) return;
    el.textContent = msg;
    container.style.display = "";
    clearTimeout(noteNoticeTimer);
    noteNoticeTimer = setTimeout(function () {
      container.style.display = "none";
    }, 5000);
  }

  function initNotesManager(container) {
    if (!container) return null;
    var image = document.getElementById("image");
    if (!image) return null;
    var postId = parseInt(container.getAttribute("data-post-id"), 10) || 0;
    var logged = container.getAttribute("data-logged-in") !== "0";
    var all = [];
    var counter = -1; // Moebooru: new notes get -1, -2, ...
    var zindex = 0;
    var noteShowingBody = null;

    // Moebooru NotesManager.ratio: image.width / large_width (the bare
    // attribute Moebooru's image_tag renders on #image).
    function ratio() {
      var large = parseInt(image.getAttribute("large_width"), 10) || 0;
      if (!large || !image.width) return 1;
      return image.width / large;
    }
    function clip(v, lo, hi) { return Math.max(lo, Math.min(hi, v)); }
    function csrfToken() { return getCookie("csrftoken") || ""; }
    function postForm(url, params) {
      var body = new URLSearchParams();
      Object.keys(params).forEach(function (k) { body.append(k, params[k]); });
      return fetch(url, {
        method: "POST",
        credentials: "same-origin",
        headers: {
          "Content-Type": "application/x-www-form-urlencoded;charset=UTF-8",
          "X-CSRFToken": csrfToken(),
          "X-Requested-With": "XMLHttpRequest"
        },
        body: body
      }).then(function (r) {
        return r.json().catch(function () { return {}; })
          .then(function (j) { return { ok: r.ok, json: j }; });
      });
    }

    // Moebooru NotesManager#getInsertionPosition: 20px from the image's
    // top-left; when the image is scrolled off-screen the visible part
    // starts at its top (or left) edge — hence the negative clamp.
    // scale=true converts to full-size px (new-note creation).
    function insertionPosition(scale) {
      var rect = image.getBoundingClientRect();
      var res = [rect.top, rect.left].map(function (x) {
        return -Math.min(x, 0) + 20;
      });
      if (scale) {
        var r = ratio();
        res = res.map(function (x) { return x / r; });
      }
      return res; // [top, left]
    }

    // Moebooru NotesManager#updateNoteCount.
    function updateNoteCount() {
      var el = document.getElementById("note-count");
      if (!el) return;
      if (all.length > 0) {
        var label = all.length === 1 ? "note" : "notes";
        el.innerHTML =
          'This post has <a href="/note/history/?post_id=' + postId + '">' +
          all.length + " " + label + "</a>";
      } else {
        el.innerHTML = "";
      }
    }

    function Note(id, isNew, rawBody, box, bodyEl) {
      this.id = id;
      this.isNew = isNew;
      this.box = box;
      this.corner = box.querySelector(".note-corner");
      this.bodyEl = bodyEl;
      // Moebooru: cache the full-size dimensions from the DOM before the
      // first adjustScale (the server renders full-size px).
      this.fullsize = {
        left: box.offsetLeft,
        top: box.offsetTop,
        width: box.clientWidth,
        height: box.clientHeight
      };
      this.old = { raw_body: rawBody, formatted: bodyEl.innerHTML };
      for (var p in this.fullsize) this.old[p] = this.fullsize[p];
      // Moebooru: translucent (0.2 while unsaved, 0.5 once saved).
      box.style.opacity = isNew ? "0.2" : "0.5";
      if (isNew && rawBody === "") {
        this.bodyfit = true;
        bodyEl.style.height = "100px";
      }
      this.adjustScale();
      this.bind();
    }
    Note.prototype.textValue = function () {
      return (this.old.raw_body || "").replace(/^\s+|\s+$/g, "");
    };
    Note.prototype.adjustScale = function () {
      var r = ratio();
      this.box.style.left = this.fullsize.left * r + "px";
      this.box.style.top = this.fullsize.top * r + "px";
      this.box.style.width = this.fullsize.width * r + "px";
      this.box.style.height = this.fullsize.height * r + "px";
    };
    Note.prototype.bind = function () {
      var self = this;
      // Moebooru Note#dragStart/#drag: ClipRange(5, image - box - 5).
      this.box.addEventListener("mousedown", function (e) {
        if (e.target === self.corner) return; // the corner resizes
        if (e.button !== 0) return;
        e.preventDefault();
        self.dragging = true;
        self.hideBody(true);
        var startX = e.clientX, startY = e.clientY;
        var startL = self.box.offsetLeft, startT = self.box.offsetTop;
        function move(ev) {
          var l = clip(startL + ev.clientX - startX,
                       5, image.clientWidth - self.box.clientWidth - 5);
          var t = clip(startT + ev.clientY - startY,
                       5, image.clientHeight - self.box.clientHeight - 5);
          self.box.style.left = l + "px";
          self.box.style.top = t + "px";
          var r = ratio();
          self.fullsize.left = l / r;
          self.fullsize.top = t / r;
        }
        function up() {
          document.removeEventListener("mousemove", move);
          document.removeEventListener("mouseup", up);
          self.dragging = false;
          self.showBody();
        }
        document.addEventListener("mousemove", move);
        document.addEventListener("mouseup", up);
      });
      // Moebooru Note#resizeStart/#resize: ClipRange(10, image - origin - 5).
      this.corner.addEventListener("mousedown", function (e) {
        if (e.button !== 0) return;
        e.preventDefault();
        e.stopPropagation();
        self.dragging = true;
        self.hideBody(true);
        var startX = e.clientX, startY = e.clientY;
        var startW = self.box.clientWidth, startH = self.box.clientHeight;
        var boxL = self.box.offsetLeft, boxT = self.box.offsetTop;
        function move(ev) {
          var w = clip(startW + ev.clientX - startX,
                       10, image.clientWidth - boxL - 5);
          var h = clip(startH + ev.clientY - startY,
                       10, image.clientHeight - boxT - 5);
          self.box.style.width = w + "px";
          self.box.style.height = h + "px";
          var r = ratio();
          self.fullsize.width = w / r;
          self.fullsize.height = h / r;
        }
        function up() {
          document.removeEventListener("mousemove", move);
          document.removeEventListener("mouseup", up);
          self.dragging = false;
        }
        document.addEventListener("mousemove", move);
        document.addEventListener("mouseup", up);
      });
      // Moebooru: box and body share the 250 ms hide timer.
      this.box.addEventListener("mouseenter", function () { self.showBody(); });
      this.box.addEventListener("mouseleave", function () { self.scheduleHide(); });
      this.bodyEl.addEventListener("mouseenter", function () { self.showBody(); });
      this.bodyEl.addEventListener("mouseleave", function () { self.scheduleHide(); });
      this.bodyEl.addEventListener("click", function (e) {
        e.stopPropagation();
        if (self.dragging) return;
        self.showEditBox();
      });
    };
    Note.prototype.showBody = function () {
      if (this.dragging) return;
      this.cancelHide();
      if (noteShowingBody === this) return;
      if (noteShowingBody) noteShowingBody.hideBody(true);
      noteShowingBody = this;
      if (zindex >= 9) {
        // Moebooru: no more than 10 layers (+1 for the body, always on top).
        zindex = 0;
        all.forEach(function (n) { n.box.style.zIndex = "0"; });
      }
      this.box.style.zIndex = String(++zindex);
      this.bodyEl.style.zIndex = "10";
      this.bodyEl.style.top = "0px";
      this.bodyEl.style.left = "0px";
      var dw = document.documentElement.scrollWidth;
      this.bodyEl.style.visibility = "hidden";
      this.bodyEl.style.display = "block";
      if (!this.bodyfit) {
        this.bodyEl.style.height = "auto";
        this.bodyEl.style.minWidth = "140px";
        var w = this.bodyEl.offsetWidth;
        var h = this.bodyEl.offsetHeight;
        var lo, hi, last, x;
        if (w / h < 1.6180339887) {
          // Moebooru: tall notes (lots of text) — find more pleasant
          // proportions, min-width 140..400 by bisection.
          lo = 140; hi = 400;
          while (true) {
            last = w;
            x = (lo + hi) / 2;
            this.bodyEl.style.minWidth = x + "px";
            w = this.bodyEl.offsetWidth;
            h = this.bodyEl.offsetHeight;
            if (w / h < 1.6180339887) lo = x; else hi = x;
            if (!(lo < hi && w > last)) break;
          }
        } else if (this.bodyEl.scrollWidth <= this.bodyEl.clientWidth) {
          // Moebooru: short notes (often a single line) — make the box no
          // wider than necessary (20..w, stop at a 4 px spread).
          lo = 20; hi = w;
          while (true) {
            x = (lo + hi) / 2;
            this.bodyEl.style.minWidth = x + "px";
            if (this.bodyEl.offsetHeight > h) lo = x; else hi = x;
            if (!(hi - lo > 4)) break;
          }
          if (this.bodyEl.offsetHeight > h) {
            this.bodyEl.style.minWidth = hi + "px";
          }
        }
        this.bodyfit = true;
      }
      this.bodyEl.style.top = (this.box.offsetTop + this.box.clientHeight + 5) + "px";
      // Moebooru: keep the box within the document's width — the box's
      // document-absolute left is walked up through its offsetParents.
      var l = this.box.offsetLeft;
      var parent = this.box.offsetParent;
      while (parent) { l += parent.offsetLeft; parent = parent.offsetParent; }
      l += this.bodyEl.offsetWidth + 10 - dw;
      if (l > 0) {
        this.bodyEl.style.left = (this.box.offsetLeft - l) + "px";
      } else {
        this.bodyEl.style.left = this.box.offsetLeft + "px";
      }
      this.bodyEl.style.visibility = "visible";
    };
    Note.prototype.scheduleHide = function () {
      var self = this;
      if (this.hideTimer) return;
      this.hideTimer = setTimeout(function () {
        self.hideTimer = null;
        self.hideBody();
      }, 250);
    };
    Note.prototype.cancelHide = function () {
      if (this.hideTimer) {
        clearTimeout(this.hideTimer);
        this.hideTimer = null;
      }
    };
    Note.prototype.hideBody = function (hard) {
      if (hard || !this.hideTimer) {
        if (this.hideTimer) {
          clearTimeout(this.hideTimer);
          this.hideTimer = null;
        }
        this.bodyEl.style.display = "none";
        if (noteShowingBody === this) noteShowingBody = null;
      }
    };
    Note.prototype.hideEditBox = function () {
      var b = document.getElementById("edit-box");
      if (b) b.remove();
    };
    Note.prototype.showEditBox = function () {
      this.hideEditBox();
      var self = this;
      var pos = insertionPosition(false);
      var box = document.createElement("div");
      box.id = "edit-box";
      box.style.cssText =
        "top:" + pos[0] + "px;left:" + pos[1] + "px;position:absolute;" +
        "visibility:visible;z-index:100;background:white;color:black;" +
        "border:1px solid black;padding:12px;cursor:move;";
      var form = document.createElement("form");
      form.style.cssText = "padding:0;margin:0;cursor:default;";
      form.onsubmit = function (e) { e.preventDefault(); };
      var ta = document.createElement("textarea");
      ta.id = "edit-box-text";
      ta.rows = 7;
      ta.style.cssText = "width:350px;margin:2px 2px 12px 2px;";
      ta.value = this.textValue();
      form.appendChild(ta);
      function btn(label, idSuffix, onClick) {
        var b = document.createElement("input");
        b.type = "submit";
        b.value = label;
        b.id = "note-" + idSuffix + "-" + self.id;
        b.addEventListener("click", onClick);
        form.appendChild(b);
      }
      btn("Save", "save", function () { self.save(ta.value); });
      btn("Cancel", "cancel", function () { self.cancel(); });
      btn("Remove", "remove", function () { self.remove(); });
      btn("History", "history", function () {
        self.hideEditBox();
        if (self.isNew) { noteNotice("This note has no history"); return; }
        // Moebooru goes to /history?search=notes:ID; youjo's global
        // history has no notes: search type, so the note's own history
        // page is the target.
        location.href = "/note/history/?id=" + self.id;
      });
      box.appendChild(form);
      container.appendChild(box);
      // Moebooru Note#editDrag: only when the mousedown lands on the box
      // or the form (never the textarea / buttons).
      box.addEventListener("mousedown", function (e) {
        if (e.button !== 0) return;
        var node = e.target.tagName;
        if (node !== "FORM" && node !== "DIV") return;
        e.preventDefault();
        var startX = e.clientX, startY = e.clientY;
        var startL = box.offsetLeft, startT = box.offsetTop;
        function move(ev) {
          box.style.left = (startL + ev.clientX - startX) + "px";
          box.style.top = (startT + ev.clientY - startY) + "px";
        }
        function up() {
          document.removeEventListener("mousemove", move);
          document.removeEventListener("mouseup", up);
        }
        document.addEventListener("mousemove", move);
        document.addEventListener("mouseup", up);
      });
      ta.focus();
    };
    Note.prototype.save = function (newBody) {
      var self = this;
      var text = newBody.replace(/^\s+|\s+$/g, "");
      // Moebooru: show the stripped text at once; the formatted HTML
      // arrives with the response. Keep old.formatted strictly HTML-safe
      // (escaped text until the server's sanitized formatted_body arrives)
      // so cancel() can never inject raw HTML.
      this.bodyEl.textContent = text;
      this.old.raw_body = newBody;
      this.old.formatted = this.bodyEl.innerHTML;
      for (var p in this.fullsize) this.old[p] = this.fullsize[p];
      this.hideEditBox();
      this.hideBody(true);
      this.bodyfit = false;
      var params = {
        id: this.id,
        "note[x]": Math.round(this.fullsize.left),
        "note[y]": Math.round(this.fullsize.top),
        "note[width]": Math.round(this.fullsize.width),
        "note[height]": Math.round(this.fullsize.height),
        "note[body]": newBody
      };
      if (this.isNew) params["note[post_id]"] = postId;
      noteNotice("Saving note...");
      postForm("/note/update/", params).then(function (res) {
        if (!res.ok || !res.json.new_id) {
          noteNotice("Error: " + (res.json.reason || "unknown error"));
          self.box.classList.add("unsaved");
          return;
        }
        noteNotice("Note saved");
        if (res.json.old_id < 0) {
          self.isNew = false;
          self.id = res.json.new_id;
          self.box.id = "note-box-" + self.id;
          self.bodyEl.id = "note-body-" + self.id;
          self.corner.id = "note-corner-" + self.id;
        }
        self.bodyEl.innerHTML = res.json.formatted_body;
        self.old.formatted = res.json.formatted_body;
        self.box.style.opacity = "0.5";
        self.box.classList.remove("unsaved");
      }).catch(function () {
        noteNotice("Error: unknown error");
      });
    };
    Note.prototype.cancel = function () {
      for (var p in this.fullsize) this.fullsize[p] = this.old[p];
      this.adjustScale();
      this.bodyEl.innerHTML = this.old.formatted;
      this.hideEditBox();
      this.hideBody(true);
    };
    Note.prototype.remove = function () {
      var self = this;
      this.hideEditBox();
      this.hideBody(true);
      function cleanup() {
        self.box.remove();
        self.bodyEl.remove();
        all = all.filter(function (n) { return n.id !== self.id; });
        updateNoteCount();
      }
      if (this.isNew) {
        cleanup();
        noteNotice("Note removed");
        return;
      }
      noteNotice("Removing note...");
      postForm("/note/update/", { id: this.id, "note[is_active]": "0" })
        .then(function (res) {
          if (!res.ok) {
            noteNotice("Error: " + (res.json.reason || "unknown error"));
            return;
          }
          noteNotice("Note removed");
          cleanup();
        }).catch(function () {
          noteNotice("Error: unknown error");
        });
    };

    function createNote() {
      if (!logged) {
        // Moebooru: User.run_login(false, this.create)
        location.href = "/login/?url=" +
          encodeURIComponent(location.pathname + location.search);
        return;
      }
      container.style.display = "";
      var pos = insertionPosition(true); // [top, left] in full-size px
      var box = document.createElement("div");
      box.className = "note-box unsaved";
      box.id = "note-box-" + counter;
      box.style.cssText =
        "width:150px;height:150px;top:" + pos[0] + "px;left:" + pos[1] + "px;";
      var corner = document.createElement("div");
      corner.className = "note-corner";
      corner.id = "note-corner-" + counter;
      box.appendChild(corner);
      var bodyEl = document.createElement("div");
      bodyEl.className = "note-body";
      bodyEl.id = "note-body-" + counter;
      bodyEl.title = "Click to edit";
      container.appendChild(box);
      container.appendChild(bodyEl);
      all.push(new Note(counter, true, "", box, bodyEl));
      counter -= 1;
      updateNoteCount();
    }

    // existing notes (server rendered at full-size px; rescale to the
    // display size) — the raw bodies come from window.__noteBodies (inline
    // script in post_detail.html, Moebooru: new Note(id, false, body))
    var rawBodies = window.__noteBodies || {};
    $$(".note-box", container).forEach(function (box) {
      var id = parseInt(box.id.replace("note-box-", ""), 10);
      var bodyEl = document.getElementById("note-body-" + id);
      if (!bodyEl) return;
      all.push(new Note(id, false, rawBodies[id] || "", box, bodyEl));
    });
    updateNoteCount();

    // Moebooru.dragElement: mousedown-dragging the image scrolls the page
    // (the data-drag-element flag, removed 0 ms after mouseup, suppresses
    // the click that follows the drag). Only bind on <img> so <video> native
    // seek/play/volume controls are never hijacked.
    if (image.tagName === "IMG") {
      var prevPos = [0, 0];
      image.addEventListener("dragstart", function (e) { e.preventDefault(); });
      image.addEventListener("mousedown", function (e) {
        if (e.button !== 0) return;
        e.preventDefault();
        image.style.cursor = "pointer";
        prevPos = [e.clientX, e.clientY];
        function pageScroller(ev) {
          var nx = window.pageXOffset + prevPos[0] - ev.clientX;
          var ny = window.pageYOffset + prevPos[1] - ev.clientY;
          prevPos = [ev.clientX, ev.clientY];
          window.scrollTo(nx, ny);
          image.setAttribute("data-drag-element", "1");
          ev.preventDefault();
        }
        function up() {
          document.removeEventListener("mousemove", pageScroller);
          document.removeEventListener("mouseup", up);
          setTimeout(function () { image.removeAttribute("data-drag-element"); }, 0);
          image.style.cursor = "";
        }
        document.addEventListener("mousemove", pageScroller);
        document.addEventListener("mouseup", up);
      });

      // Moebooru js-notes-manager--toggle: a plain click toggles the overlay.
      image.addEventListener("click", function () {
        if (image.getAttribute("data-drag-element") === "1") return;
        container.style.display = container.style.display === "none" ? "" : "none";
      });
    }

    // Moebooru js-notes-manager--create: the post menu's "Add translation".
    $$(".js-notes-manager--create").forEach(function (a) {
      a.addEventListener("click", function (e) {
        e.preventDefault();
        createNote();
      });
    });

    return {
      rescale: function () {
        all.forEach(function (n) { n.adjustScale(); });
      }
    };
  }

  // Moebooru Rails UJS data-method: the note history page's Revert links
  // are <a data-method="post" confirm="..."> — submit a one-off POST form
  // (honouring the confirm attribute) without a round-trip page reload.
  document.addEventListener("click", function (e) {
    var a = e.target && e.target.closest
      ? e.target.closest("a[data-method]") : null;
    if (!a) return;
    e.preventDefault();
    var msg = a.getAttribute("confirm");
    if (msg && !window.confirm(msg)) return;
    var form = document.createElement("form");
    form.method = "post";
    form.action = a.href;
    var token = document.createElement("input");
    token.type = "hidden";
    token.name = "csrfmiddlewaretoken";
    token.value = getCookie("csrftoken") || "";
    form.appendChild(token);
    document.body.appendChild(form);
    form.submit();
    form.remove();
  });
  // ------------------------------------------------------------------
  // p / n page navigation (Moebooru index keyboard shortcuts)
  // ------------------------------------------------------------------
  function currentPage() {
    var params = new URLSearchParams(location.search);
    var raw = params.get("page") || "1";
    if (raw.charAt(0) === "b" || raw.charAt(0) === "B") return 1; // keyset mode
    var n = parseInt(raw, 10);
    return Number.isFinite(n) && n > 0 ? n : 1;
  }

  function go(delta) {
    var params = new URLSearchParams(location.search);
    var page = currentPage() + delta;
    if (page < 1) return;
    params.set("page", String(page));
    location.search = params.toString();
  }

  document.addEventListener("keydown", function (ev) {
    if (ev.ctrlKey || ev.metaKey || ev.altKey) return;
    var el = ev.target;
    if (el && (el.tagName === "INPUT" || el.tagName === "TEXTAREA" ||
               el.tagName === "SELECT" || el.isContentEditable)) return;
    if (!document.getElementById("post-list")) return; // index pages only
    if (ev.key === "p" || ev.key === "P") {
      ev.preventDefault();
      go(-1);
    } else if (ev.key === "n" || ev.key === "N") {
      ev.preventDefault();
      go(1);
    }
  });

  // ------------------------------------------------------------------
  // DText spoiler blocks (Moebooru Comment#spoiler): click reveals the
  // hidden .spoilertext that follows the warning.
  // ------------------------------------------------------------------
  document.addEventListener("click", function (e) {
    var t = e.target && e.target.closest ? e.target.closest(".js-comment--spoiler") : null;
    if (!t) return;
    t.style.display = "none";
    var next = t.nextElementSibling;
    if (next && next.classList.contains("spoilertext")) next.style.display = "";
  });

  // ------------------------------------------------------------------
  // Comment index inline reply (Moebooru Comment#showReplyForm): the
  // "Reply »" link hides itself, shows the post's hidden #reply form,
  // and focuses its textarea.
  // ------------------------------------------------------------------
  document.addEventListener("click", function (e) {
    var t = e.target && e.target.closest
      ? e.target.closest(".js-comment--show-reply-form") : null;
    if (!t) return;
    e.preventDefault();
    var postId = t.getAttribute("data-comment-post-id");
    var link = document.getElementById("respond-link-" + postId);
    var box = document.getElementById("reply-" + postId);
    if (link) link.style.display = "none";
    if (box) {
      box.style.display = "block";
      var area = box.querySelector("textarea");
      if (area) area.focus();
    }
  });

  // ------------------------------------------------------------------
  // Tag alias / implication index (Moebooru js-check_all + the
  // Add/Delete button_to_function pair): "Add" reveals the add form,
  // "Delete" reveals the reason box, "Select pending" checks the
  // pending rows' checkboxes.
  // ------------------------------------------------------------------
  document.addEventListener("click", function (e) {
    var t = e.target && e.target.closest
      ? e.target.closest(
          ".js-rule-add-toggle, .js-rule-delete-toggle, .js-check-pending"
        )
      : null;
    if (!t) return;
    e.preventDefault();
    if (t.classList.contains("js-check-pending")) {
      $$(".rule-table input.pending-target").forEach(function (cb) {
        cb.checked = true;
      });
    } else if (t.classList.contains("js-rule-delete-toggle")) {
      var reasonBox = document.getElementById("reason-box");
      if (reasonBox) {
        reasonBox.style.display = "block";
        var reason = reasonBox.querySelector("input[name=reason]");
        if (reason) reason.focus();
      }
    } else {
      var addBox = document.getElementById("add-box");
      if (addBox) {
        addBox.style.display = "block";
        var first = addBox.querySelector("input[type=text]");
        if (first) first.focus();
      }
    }
  });

  // ------------------------------------------------------------------
  // Post show page
  // ------------------------------------------------------------------
  var editTab = document.getElementById("edit");
  if (editTab) {
    var commentsTab = document.getElementById("comments");

    // PostShowTabs#initialize: honour the show_defaults_to_edit cookie
    var hash = location.hash || "";
    if (getCookie("show_defaults_to_edit") === "1" &&
        hash !== "#comments" && !/^#c[0-9]+$/.test(hash)) {
      editTab.style.display = "";
      if (commentsTab) commentsTab.style.display = "none";
    }

    function showEditTab(e) {
      e.preventDefault();
      editTab.style.display = "";
      if (commentsTab) commentsTab.style.display = "none";
      setCookie("show_defaults_to_edit", "1");
      var tags = document.getElementById("post_tags");
      if (tags) tags.focus();
    }
    function showCommentsTab(e) {
      e.preventDefault();
      editTab.style.display = "none";
      if (commentsTab) commentsTab.style.display = "";
      setCookie("show_defaults_to_edit", "0");
      var area = commentsTab && commentsTab.querySelector("textarea");
      if (area) area.focus();
    }
    $$(".js-posts-show-edit-tab").forEach(function (a) { a.addEventListener("click", showEditTab); });
    $$(".js-posts-show-comments-tab").forEach(function (a) { a.addEventListener("click", showCommentsTab); });

    // Options "Add notes" → the notes manager's create mode (below)

    // resized notice: start hidden in HTML and show unless cookie is set
    var resizedNotice = document.getElementById("resized_notice");
    if (resizedNotice && getCookie("hide_resized_notice") !== "1") {
      resizedNotice.style.display = "";
    }
    $$(".js-hide-resized-notice").forEach(function (a) {
      a.addEventListener("click", function (e) {
        e.preventDefault();
        var n = document.getElementById("resized_notice");
        if (n) n.style.display = "none";
        setCookie("hide_resized_notice", "1");
      });
    });

    // Moebooru Post.resize_image() + User#always_resize_images:
    // Toggle between fitting #image to the viewport (#right-col width &
    // window.innerHeight) and its full unscaled size, keeping Notes aligned.
    var postView = document.getElementById("post-view");
    var mainImg = document.getElementById("image");
    function toggleResizeImage(forceFit) {
      if (!mainImg || mainImg.tagName !== "IMG") return;
      if (mainImg._origWidth == null) {
        mainImg._origWidth = parseInt(mainImg.getAttribute("width"), 10) || mainImg.naturalWidth || mainImg.clientWidth;
        mainImg._origHeight = parseInt(mainImg.getAttribute("height"), 10) || mainImg.naturalHeight || mainImg.clientHeight;
      }
      var ow = mainImg._origWidth;
      var oh = mainImg._origHeight;
      if (!ow || !oh) return;
      var currentScale = mainImg._scaleFactor != null
        ? mainImg._scaleFactor
        : (mainImg.clientWidth ? mainImg.clientWidth / ow : 1);
      var fit = (forceFit === true) ? true : (currentScale >= 0.999);
      var ratio = 1;
      if (fit) {
        var rightCol = document.getElementById("right-col");
        var clientW = (rightCol ? rightCol.clientWidth : window.innerWidth) - 15;
        var clientH = window.innerHeight - 15;
        if (clientW > 50) ratio = Math.min(ratio, clientW / ow);
        if (clientH > 50) ratio = Math.min(ratio, clientH / oh);
      }
      mainImg.width = Math.max(1, Math.round(ow * ratio));
      mainImg.height = Math.max(1, Math.round(oh * ratio));
      mainImg._scaleFactor = ratio;
      var wrap = mainImg.closest ? mainImg.closest(".post-image-wrap") : null;
      if (ratio >= 0.999) {
        mainImg.classList.add("is-fullsize");
        mainImg.style.maxWidth = "none";
        if (wrap) wrap.classList.add("is-fullsize");
      } else {
        mainImg.classList.remove("is-fullsize");
        mainImg.style.maxWidth = "";
        if (wrap) wrap.classList.remove("is-fullsize");
      }
      if (notesManager) notesManager.rescale();
    }
    $$(".js-post-resize").forEach(function (a) {
      a.addEventListener("click", function (e) {
        e.preventDefault();
        toggleResizeImage();
      });
    });
    if (postView && postView.getAttribute("data-always-resize") === "1" && mainImg && mainImg.tagName === "IMG") {
      toggleResizeImage(true);
    }

    // "View larger version" swaps the displayed sample for the unscaled
    // full-resolution original (large_width x large_height) with drag-to-pan.
    $$(".highres-show").forEach(function (a) {
      a.addEventListener("click", function (e) {
        var img = document.getElementById("image");
        if (!img || !a.getAttribute("href")) return;
        e.preventDefault();
        var lw = parseInt(img.getAttribute("large_width"), 10);
        var lh = parseInt(img.getAttribute("large_height"), 10);
        if (lw > 0 && lh > 0) {
          img.width = lw;
          img.height = lh;
          img._origWidth = lw;
          img._origHeight = lh;
          img._scaleFactor = 1;
        }
        img.classList.add("is-fullsize");
        img.style.maxWidth = "none";
        var wrap = img.closest ? img.closest(".post-image-wrap") : null;
        if (wrap) wrap.classList.add("is-fullsize");
        img.addEventListener("load", function onFullLoad() {
          img.removeEventListener("load", onFullLoad);
          if (notesManager) notesManager.rescale();
        });
        img.src = a.getAttribute("href");
        var n = document.getElementById("resized_notice");
        if (n) n.style.display = "none";
        if (notesManager) notesManager.rescale();
      });
    });

    // Moebooru post/show.html.erb: pressing 'b' jumps to /post/browse#<id>
    if (postView && postView.getAttribute("data-browse-url")) {
      document.addEventListener("keydown", function (ev) {
        if (ev.ctrlKey || ev.metaKey || ev.altKey) return;
        var el = ev.target;
        if (el && (el.tagName === "INPUT" || el.tagName === "TEXTAREA" ||
                   el.tagName === "SELECT" || el.isContentEditable)) return;
        if (ev.key === "b" || ev.key === "B") {
          ev.preventDefault();
          location.href = postView.getAttribute("data-browse-url");
        }
      });
    }

    // deep-link #cNNN: scroll to the comment
    if (/^#c[0-9]+$/.test(location.hash)) {
      var target = document.querySelector(location.hash);
      if (target) {
        target.scrollIntoView();
        target.style.background = "#333";
        setTimeout(function () { target.style.background = ""; }, 1500);
      }
    }
  }

  // ------------------------------------------------------------------
  // RelatedTags — vanilla port of Moebooru classes/related_tags.js
  // Works on BOTH post show (#post_tags / #post_source) and /upload/
  // (#tags / #source).
  // ------------------------------------------------------------------
  var relatedTarget = document.getElementById("related");
  var relatedSource = document.getElementById("post_tags") ||
                      (document.getElementById("post-add") && document.getElementById("tags"));
  if (relatedSource && relatedTarget) {
    function relatedParseTags(s) { return (s || "").match(/\S+/g) || []; }
    function myTags() { return relatedParseTags(getCookie("my_tags")); }
    function recentTags() { return relatedParseTags(getCookie("recent_tags")); }

    function relatedHighlightList() {
      var current = {};
      relatedParseTags(relatedSource.value).forEach(function (t) { current[t] = true; });
      $$(".js-related_tags--tag_link", relatedTarget).forEach(function (a) {
        a.classList.toggle("highlighted", !!current[a.getAttribute("data-tag")]);
      });
    }

    function buildRelatedList(title, tags, options) {
      var opts = options || {};
      var col = document.createElement("div");
      col.className = "tag-column";
      var h = document.createElement("h6");
      h.textContent = title.replace(/_/g, " ");
      if (opts.addAll && tags.length) {
        h.appendChild(document.createTextNode(" ("));
        var addAllLink = document.createElement("a");
        addAllLink.href = "#";
        addAllLink.className = "js-related_tags--add_all";
        addAllLink.textContent = "add all";
        h.appendChild(addAllLink);
        h.appendChild(document.createTextNode(")"));
      }
      col.appendChild(h);
      var ul = document.createElement("ul");
      var list = opts.preserveOrder ? tags.slice() : tags.slice().sort();
      list.forEach(function (entry) {
        var tag = typeof entry === "string" ? entry : entry.name;
        if (!tag) return;
        var a = document.createElement("a");
        a.textContent = tag.replace(/_/g, " ");
        a.href = "/?tags=" + encodeURIComponent(tag);
        a.setAttribute("data-tag", tag);
        a.className = "js-related_tags--tag_link";
        if (typeof entry !== "string" && entry.score != null) {
          a.title = Math.round(entry.score * 100) + "% confidence";
        }
        var li = document.createElement("li");
        if (typeof entry !== "string" && entry.tag_type) {
          li.className = "tag-type-" + entry.tag_type;
        }
        li.appendChild(a);
        ul.appendChild(li);
      });
      col.appendChild(ul);
      return col;
    }

    function refreshRelatedList(extra, extraOpts) {
      relatedTarget.innerHTML = "";
      var added = false;
      if (myTags().length) { relatedTarget.appendChild(buildRelatedList("My Tags", myTags())); added = true; }
      if (recentTags().length) { relatedTarget.appendChild(buildRelatedList("Recent Tags", recentTags())); added = true; }
      if (extra) {
        Object.keys(extra).forEach(function (title) {
          if (extra[title] && extra[title].length) {
            relatedTarget.appendChild(
              buildRelatedList(title, extra[title], extraOpts && extraOpts[title])
            );
            added = true;
          }
        });
      }
      if (!added) relatedTarget.innerHTML = "<em>None</em>";
      relatedHighlightList();
    }

    function fetchStart(message) {
      relatedTarget.innerHTML = "";
      var em = document.createElement("em");
      em.textContent = message || "Fetching...";
      relatedTarget.appendChild(em);
    }

    function downscaleImageForTagger(file, maxDim) {
      return new Promise(function (resolve) {
        if (!file || typeof URL === "undefined" || !URL.createObjectURL) {
          resolve(file);
          return;
        }
        var objUrl = URL.createObjectURL(file);
        var img = new Image();
        img.onload = function () {
          try {
            var w = img.naturalWidth || 0;
            var h = img.naturalHeight || 0;
            if (!w || !h) {
              URL.revokeObjectURL(objUrl);
              resolve(file);
              return;
            }
            var scale = Math.min(1, maxDim / Math.max(w, h));
            var tw = Math.max(1, Math.round(w * scale));
            var th = Math.max(1, Math.round(h * scale));
            var canvas = document.createElement("canvas");
            canvas.width = tw;
            canvas.height = th;
            var ctx = canvas.getContext("2d");
            if (!ctx || !canvas.toBlob) {
              URL.revokeObjectURL(objUrl);
              resolve(file);
              return;
            }
            ctx.fillStyle = "#ffffff";
            ctx.fillRect(0, 0, tw, th);
            ctx.drawImage(img, 0, 0, tw, th);
            canvas.toBlob(function (blob) {
              URL.revokeObjectURL(objUrl);
              resolve(blob || file);
            }, "image/jpeg", 0.9);
          } catch (_err) {
            URL.revokeObjectURL(objUrl);
            resolve(file);
          }
        };
        img.onerror = function () {
          URL.revokeObjectURL(objUrl);
          resolve(file);
        };
        img.src = objUrl;
      });
    }

    function runAutoTag(triggerEl, headers) {
      var postId = triggerEl.getAttribute("data-post-id");
      var submitFormData = function (fd) {
        fetchStart("Suggesting tags...");
        fetch("/tag/suggest.json", {
          method: "POST",
          credentials: "same-origin",
          headers: headers,
          body: fd
        }).then(function (r) {
          return r.json().catch(function () { return {}; }).then(function (data) {
            if (!r.ok || !data.success) {
              throw new Error(data.reason || ("Auto-tagger error (HTTP " + r.status + ")"));
            }
            return data;
          });
        }).then(function (data) {
          var tags = data.tags || [];
          if (!tags.length) {
            blNotice("No tags matched the current confidence threshold.");
            refreshRelatedList();
            return;
          }
          refreshRelatedList(
            { "Suggested Tags": tags },
            { "Suggested Tags": { preserveOrder: true, addAll: true } }
          );
        }).catch(function (err) {
          blNotice(err && err.message ? err.message : "Could not fetch tag suggestions.");
          refreshRelatedList();
        });
      };

      if (postId) {
        var fdPost = new FormData();
        fdPost.append("post_id", postId);
        submitFormData(fdPost);
        return;
      }

      var fileEl = document.getElementById("file");
      var chosen = fileEl && fileEl.files && fileEl.files[0];
      if (chosen) {
        if ((chosen.type && /^video\//i.test(chosen.type)) || /\.(mp4|webm|mkv|mov)$/i.test(chosen.name || "")) {
          blNotice("Auto-tagging is only supported for images.");
          return;
        }
        fetchStart("Preparing image...");
        downscaleImageForTagger(chosen, 512).then(function (blob) {
          var fdFile = new FormData();
          var fname = blob === chosen ? (chosen.name || "upload.jpg") : "upload.jpg";
          fdFile.append("file", blob, fname);
          submitFormData(fdFile);
        });
        return;
      }

      var srcEl = document.getElementById("source") || document.getElementById("post_source");
      var src = (srcEl && srcEl.value) ? srcEl.value.trim() : "";
      if (src.length && /^https?:\/\//i.test(src)) {
        var fdUrl = new FormData();
        fdUrl.append("url", src);
        submitFormData(fdUrl);
        return;
      }

      blNotice("Select an image file or enter a source URL first.");
    }

    function relatedGetTags() {
      var selectFrom = relatedSource.selectionStart;
      var selectTo = relatedSource.selectionEnd;
      var tags = relatedSource.value;
      if (tags.length !== 0 && selectFrom !== 0 && selectFrom !== tags.length) {
        var selectionStart = tags.slice(0, selectFrom).lastIndexOf(" ");
        var selectionEnd = tags.indexOf(" ", selectTo);
        if (selectionStart === -1) selectionStart = 0;
        if (selectionEnd === -1) selectionEnd = undefined;
        tags = tags.slice(selectionStart, selectionEnd);
      }
      return tags;
    }

    function relatedRun(e) {
      e.preventDefault();
      var tags = relatedParseTags(relatedGetTags());
      var type = e.currentTarget.getAttribute("data-type");
      var headers = { "X-CSRFToken": getCookie("csrftoken") || "" };
      if (type === "auto-tag") {
        runAutoTag(e.currentTarget, headers);
        return;
      }
      if (type === "artist-url") {
        var srcEl = document.getElementById("post_source") || document.getElementById("source");
        var src = (srcEl && srcEl.value) ? srcEl.value.trim() : "";
        if (!(src.length && /^https?:\/\//.test(src))) {
          blNotice("Enter an http(s) source URL first.");
          return;
        }
        fetchStart();
        var artistParams = new URLSearchParams();
        artistParams.append("url", src);
        artistParams.append("limit", "10");
        fetch("/artist.json", {
          method: "POST",
          credentials: "same-origin",
          headers: headers,
          body: artistParams
        }).then(function (r) {
          if (!r.ok) throw new Error("artist fetch failed");
          return r.json();
        }).then(function (data) {
          refreshRelatedList({ Artist: (data || []).map(function (a) { return a.name; }) });
        }).catch(function () {
          relatedTarget.innerHTML = "<em>None</em>";
        });
        return;
      }
      if (!tags.length) return;
      if (type === "all") type = null;
      fetchStart();
      var params = new URLSearchParams();
      params.append("tags", tags.join(" "));
      if (type) params.append("type", type);
      fetch("/tag/related.json?" + params.toString(), {
        method: "GET",
        credentials: "same-origin",
        headers: headers
      }).then(function (r) {
        if (!r.ok) throw new Error("related fetch failed");
        return r.json();
      }).then(function (data) {
        var collection = {};
        Object.keys(data || {}).forEach(function (name) {
          collection[name] = (data[name] || []).map(function (item) {
            return Array.isArray(item) ? item[0] : (item && item.name ? item.name : "");
          }).filter(Boolean);
        });
        refreshRelatedList(collection);
      }).catch(function () {
        relatedTarget.innerHTML = "<em>None</em>";
      });
    }

    function relatedToggleTag(e) {
      var addAll = e.target.closest ? e.target.closest("a.js-related_tags--add_all") : null;
      if (addAll) {
        e.preventDefault();
        var col = addAll.closest(".tag-column");
        if (!col) return;
        var currentVal = relatedSource.value;
        var existing = currentVal.trim() ? currentVal.trim().split(/\s+/) : [];
        var seen = {};
        existing.forEach(function (t) { seen[t] = true; });
        $$("a.js-related_tags--tag_link", col).forEach(function (a) {
          var t = a.getAttribute("data-tag") || a.textContent.replace(/\s/g, "_");
          if (t && !seen[t]) {
            seen[t] = true;
            existing.push(t);
          }
        });
        var joined = existing.length ? existing.join(" ") + " " : "";
        relatedSource.value = joined;
        relatedSource.selectionStart = joined.length;
        relatedHighlightList();
        relatedSource.focus();
        return;
      }
      var anchor = e.target.closest ? e.target.closest("a.js-related_tags--tag_link") : null;
      if (!anchor) return;
      e.preventDefault();
      var tagName = anchor.getAttribute("data-tag") || anchor.textContent.replace(/\s/g, "_");
      var currentTags = relatedSource.value;
      var jumpToEnd = relatedSource.selectionStart === currentTags.length;
      var tokens = currentTags.trim() ? currentTags.trim().split(/\s+/) : [];
      var newVal;
      if (anchor.classList.contains("highlighted")) {
        newVal = tokens.filter(function (t) { return t !== tagName; }).join(" ");
      } else {
        tokens.push(tagName);
        newVal = tokens.join(" ");
      }
      newVal = newVal ? newVal + " " : "";
      relatedSource.value = newVal;
      if (jumpToEnd) relatedSource.selectionStart = newVal.length;
      relatedHighlightList();
      relatedSource.focus();
    }

    $$("[data-toggle='related-tags']").forEach(function (a) {
      a.addEventListener("click", relatedRun);
    });
    relatedTarget.addEventListener("click", relatedToggleTag);
    relatedSource.addEventListener("input", relatedHighlightList);
    relatedSource.addEventListener("keyup", relatedHighlightList);
    var autoload = $(".js-related-tags--autoload");
    if (autoload) {
      autoload.click();
    } else {
      refreshRelatedList();
    }
  }

  // Global comment quote handler (works on post show, /comment/, and /comment/<id>/)
  document.addEventListener("click", function (e) {
    var a = e.target && e.target.closest ? e.target.closest(".js-comment--quote") : null;
    if (!a) return;
    e.preventDefault();
    var comment = a.closest(".comment");
    if (!comment) return;
    var postId = a.getAttribute("data-post-id");
    var area = postId ? document.getElementById("reply-text-" + postId) : null;
    if (!area) {
      var parentScope = comment.closest("#comments, div.col2, #comment-show");
      area = parentScope ? parentScope.querySelector("textarea") : null;
    }
    if (!area) return;
    if (postId) {
      var link = document.getElementById("respond-link-" + postId);
      var box = document.getElementById("reply-" + postId);
      if (link) link.style.display = "none";
      if (box) box.style.display = "block";
    }
    var authorEl = comment.querySelector(".author h6 a, .author h6");
    var author = authorEl ? (authorEl.textContent || "").trim() : "Anonymous";
    var bodyEl = comment.querySelector(".body");
    var rawBody = bodyEl ? (bodyEl.innerText || bodyEl.textContent || "").trim() : "";
    var quoteText = "[quote]" + author + " said:\n" + rawBody + "\n[/quote]\n\n";
    area.value = quoteText + area.value;
    area.focus();
  });

  // Notes manager: bound on any page that has a #note-container and #image
  // (Moebooru initialises NotesManager on the post show page).
  var notesManager = initNotesManager(document.getElementById("note-container"));

  // ------------------------------------------------------------------
  // History page (Moebooru app/javascript/src/classes/history.js)
  //   * click a row to select it (ctrl/meta to add, shift for a range,
  //     drag to extend a range)
  //   * clicking the post / user / change cells fills the search box
  //   * Undo / Redo POST the selected row ids to /history/undo/
  // ------------------------------------------------------------------
  var historyTable = document.getElementById("history");
  if (historyTable && (document.getElementById("undo") || historyTable.querySelector("tr[data-post], tr[data-pool]"))) {
    initHistoryPage(historyTable);
  }

  function initHistoryPage(table) {
    var searchInput = document.getElementById("search");
    var undoLink = document.getElementById("undo");
    var redoLink = document.getElementById("redo");
    var rows = Array.prototype.slice.call(table.querySelectorAll("tr[id^=r]")).filter(function (tr) {
      return /^rp?\d+$/.test(tr.id);
    });
    var selected = rows.map(function () { return false; });
    var lastClick = -1;
    var dragging = false;

    function csrfToken() {
      var m = document.cookie.match(/(?:^|; )csrftoken=([^;]*)/);
      return m ? decodeURIComponent(m[1]) : "";
    }
    function selectedCount() {
      return selected.reduce(function (n, on) { return n + (on ? 1 : 0); }, 0);
    }
    function setRange(first, last, on) {
      if (last < first) { var t = first; first = last; last = t; }
      for (var i = first; i <= last; i++) {
        selected[i] = on;
        rows[i].classList.toggle("selected", on);
      }
      updateButtons();
    }
    function updateButtons() {
      var on = selectedCount() > 0;
      [undoLink, redoLink].forEach(function (el) {
        if (el) el.classList.toggle("footer-disabled", !on);
      });
    }
    function rowFromEvent(e) {
      var tr = e.target.closest ? e.target.closest("tr[id^=r]") : null;
      if (!tr) return -1;
      return rows.indexOf(tr);
    }

    function clearAllSelected() {
      for (var k = 0; k < rows.length; k++) {
        selected[k] = false;
        rows[k].classList.remove("selected");
      }
    }

    table.addEventListener("mousedown", function (e) {
      if (e.button !== 0) return;
      if (e.target && e.target.closest && e.target.closest("a")) return;
      var i = rowFromEvent(e);
      if (i === -1) return;
      dragging = true;
      document.addEventListener("mouseup", function up() {
        dragging = false;
        document.removeEventListener("mouseup", up);
      });
      if (e.shiftKey && lastClick !== -1) {
        var from = Math.min(lastClick, i), to = Math.max(lastClick, i);
        clearAllSelected();
        setRange(from, to, true);
      } else if (!e.ctrlKey && !e.metaKey) {
        var wasOnlyThis = selected[i] && selectedCount() === 1;
        clearAllSelected();
        setRange(i, i, !wasOnlyThis);
        lastClick = i;
      } else {
        selected[i] = !selected[i];
        rows[i].classList.toggle("selected", selected[i]);
        updateButtons();
        lastClick = i;
      }
      e.preventDefault();
    });
    table.addEventListener("mouseover", function (e) {
      if (!dragging || e.shiftKey) return;
      var i = rowFromEvent(e);
      if (i === -1 || lastClick === -1) return;
      var from = Math.min(lastClick, i), to = Math.max(lastClick, i);
      clearAllSelected();
      setRange(from, to, true);
    });

    // Moebooru history#index: #hover-thumb preview on post row hover
    var histThumb = document.getElementById("hover-thumb");
    if (histThumb) {
      rows.forEach(function (tr) {
        var purl = tr.getAttribute("data-preview-url");
        if (!purl) return;
        tr.addEventListener("mouseenter", function () {
          var pw = parseInt(tr.getAttribute("data-preview-w"), 10) || 150;
          var ph = parseInt(tr.getAttribute("data-preview-h"), 10) || 150;
          histThumb.src = purl;
          histThumb.width = pw;
          histThumb.height = ph;
          var rect = tr.getBoundingClientRect();
          var top = rect.top + window.scrollY - 2;
          var maxTop = table.getBoundingClientRect().bottom + window.scrollY - ph - 4;
          histThumb.style.top = Math.max(0, Math.min(top, maxTop)) + "px";
          histThumb.style.display = "block";
        });
      });
      table.addEventListener("mouseleave", function () {
        histThumb.style.display = "none";
      });
    }

    // Moebooru: clicking the post / user / change cells also fills the
    // search box. Handlers live on the cells (not the links) and do not
    // preventDefault, so the links keep normal navigation on plain click.
    rows.forEach(function (tr) {
      var idCell = tr.querySelector("td.id");
      if (idCell) idCell.addEventListener("click", function () {
        if (!searchInput) return;
        var poolId = tr.getAttribute("data-pool");
        if (poolId !== null) {
          searchInput.value = "pool:" + poolId;
        } else {
          searchInput.value = "post:" + tr.getAttribute("data-post");
        }
      });
      var authorCell = tr.querySelector("td.author");
      if (authorCell) authorCell.addEventListener("click", function () {
        var u = tr.getAttribute("data-user");
        if (u && searchInput) searchInput.value = "user:" + u;
      });
      var changeCell = tr.querySelector("td.change");
      if (changeCell) changeCell.addEventListener("click", function () {
        // row ids are r<post-history-id> / rp<pool-history-id>
        if (searchInput) searchInput.value = "change:" + tr.id.replace(/^rp?/, "");
      });
    });

    function doUndo(isRedo) {
      var ids = [];
      rows.forEach(function (tr, i) {
        // Only post rows are undoable; pool rows are excluded.
        if (selected[i] && tr.hasAttribute("data-post")) ids.push(tr.id.slice(1));
      });
      if (!ids.length) return;
      var body = new URLSearchParams();
      body.append("id", ids.join(","));
      body.append("redo", isRedo ? "1" : "0");
      fetch("/history/undo/", {
        method: "POST",
        credentials: "same-origin",
        headers: {
          "Content-Type": "application/x-www-form-urlencoded;charset=UTF-8",
          "X-CSRFToken": csrfToken(),
          "X-Requested-With": "XMLHttpRequest"
        },
        body: body
      }).then(function (r) {
        return r.json().catch(function () { return {}; }).then(function (j) {
          return { ok: r.ok, json: j };
        });
      }).then(function (res) {
        var msgs = [];
        if (res.json.successful > 0) {
          msgs.push(res.json.successful + " change" +
            (res.json.successful === 1 ? "" : "s") +
            (isRedo ? " reapplied" : " undone") + ".");
        }
        (res.json.errors || []).forEach(function (m) { msgs.push(m); });
        if (!res.ok) msgs.unshift(res.json.reason || "Error");
        blNotice(msgs.join(" ") || (isRedo ? "Reapplied." : "Undone."));
        if (res.json.successful > 0) setTimeout(function () { location.reload(); }, 700);
      }).catch(function () { blNotice("Error contacting server."); });
    }
    var historyFooter = $(".history-footer");
    var historyLogged = (historyFooter && historyFooter.getAttribute("data-logged-in") === "1") || !!getCookie("user_id");
    if (undoLink) undoLink.addEventListener("click", function (e) {
      e.preventDefault();
      if (!historyLogged) {
        location.href = "/login/?url=" + encodeURIComponent(location.pathname + location.search);
        return;
      }
      doUndo(false);
    });
    if (redoLink) redoLink.addEventListener("click", function (e) {
      e.preventDefault();
      if (!historyLogged) {
        location.href = "/login/?url=" + encodeURIComponent(location.pathname + location.search);
        return;
      }
      doUndo(true);
    });
    // Moebooru History.init(): start with undo/redo disabled.
    updateButtons();
  }

  // ------------------------------------------------------------------
  // Pool pages (Moebooru app/javascript/src/classes/pool.js)
  //   * pool index: hovering a row shows the pool's sample post preview
  //     at its actual preview dimensions (Moebooru Post.init_hover_thumb /
  //     hover_thumb_mouse_over: src = preview_url, sized to
  //     actual_preview_width/height, aligned to the row top with -2px for
  //     the border, clamped to the container bottom with 4px for borders)
  //   * pool show: the "Delete mode" checkbox intercepts thumbnail clicks
  //     and POSTs to /pool/<pool_id>/remove_post/<post_id>/ (the removed
  //     thumbnail stays, dimmed, like Moebooru's .deleted class)
  //   * pool order: auto order (fill by step), reverse, +/-1 shift from a
  //     row down (Moebooru orderShift)
  // ------------------------------------------------------------------
  initPoolIndexPage();

  function initPoolIndexPage() {
    var container = document.getElementById("pool-index");
    var table = document.getElementById("pool-index-table");
    var thumb = document.getElementById("hover-thumb");
    var samples = window.POOL_SAMPLES || {};
    if (!container || !table || !thumb) return;
    var rows = Array.prototype.slice.call(
      table.querySelectorAll("tr[id^=p]")
    );
    rows.forEach(function (row) {
      var s = samples[row.id.slice(1)];
      if (!s) return;
      row.addEventListener("mouseenter", function () {
        thumb.src = s.url;
        thumb.style.width = s.width + "px";
        thumb.style.height = s.height + "px";
        var tr = row.getBoundingClientRect();
        var cr = container.getBoundingClientRect();
        // aligned to the row top, -2 for the 2px top border
        var y = (tr.top - cr.top) - 2;
        // if the image overflows the container bottom, shift up to stay in
        // the container (4 for the 2px top and bottom borders), unless
        // that would put it over the top
        var bottom = cr.height - 1;
        if (y + s.height > bottom) {
          var yAligned = bottom - s.height - 4;
          if (yAligned >= 0) y = yAligned;
        }
        thumb.style.top = y + "px";
        thumb.style.display = "block";
      });
      row.addEventListener("mouseleave", function (e) {
        // Moebooru: keep it up while the pointer moves onto the thumb
        if (e.relatedTarget === thumb) return;
        thumb.style.display = "none";
      });
    });
    thumb.addEventListener("mouseleave", function () {
      thumb.style.display = "none";
    });
  }

  var delMode = document.getElementById("del-mode");
  if (delMode) initPoolShowPage(delMode);

  function initPoolShowPage(checkbox) {
    function csrfToken() {
      var m = document.cookie.match(/(?:^|; )csrftoken=([^;]*)/);
      return m ? decodeURIComponent(m[1]) : "";
    }
    var info = document.getElementById("info");
    if (info) {
      checkbox.addEventListener("change", function () {
        info.style.display = checkbox.checked ? "block" : "none";
      });
    }
    var list = document.getElementById("post-list-posts");
    var poolId = window.POOL_ID;
    if (!list || !poolId) return;
    list.addEventListener("click", function (e) {
      if (!checkbox.checked) return;
      var a = e.target.closest ? e.target.closest("a.thumb") : null;
      if (!a) return;
      var li = a.closest("li[id^=p]");
      if (!li || li.classList.contains("deleted")) return;
      e.preventDefault();
      var postId = li.id.slice(1);
      fetch("/pool/" + poolId + "/remove_post/" + postId + "/", {
        method: "POST",
        credentials: "same-origin",
        headers: {
          "X-CSRFToken": csrfToken(),
          "X-Requested-With": "XMLHttpRequest"
        }
      }).then(function (r) {
        if (!r.ok) throw new Error("http " + r.status);
        li.classList.add("deleted");
      }).catch(function () {
        alert("Error removing post from pool");
      });
    });
  }

  var orderAutofill = document.getElementById("pool-order-autofill");
  if (orderAutofill) initPoolOrderPage(orderAutofill);

  function initPoolOrderPage(autofill) {
    var fields = Array.prototype.slice.call(
      document.querySelectorAll("input.pp")
    );
    autofill.addEventListener("click", function () {
      var step = parseInt(prompt("Interval between sequence values?"), 10);
      if (isNaN(step)) return;
      var i = 0;
      fields.forEach(function (x) {
        x.value = i;
        i += step;
      });
    });
    var reverse = document.getElementById("pool-order-reverse");
    if (reverse) reverse.addEventListener("click", function () {
      var orders = fields.map(function (x) { return x.value; });
      var i = orders.length - 1;
      fields.forEach(function (x) {
        x.value = orders[i];
        i -= 1;
      });
    });
    // Moebooru orderShift(start, offset): +N/-N to every field at or below
    // the clicked row.
    Array.prototype.slice.call(document.querySelectorAll("a.pp-shift"))
      .forEach(function (link) {
        link.addEventListener("click", function (e) {
          e.preventDefault();
          var offset = parseInt(link.getAttribute("data-offset"), 10);
          var cell = link.parentNode;
          var target = cell ? cell.querySelector("input.pp") : null;
          var start = fields.indexOf(target);
          if (start < 0) return;
          for (var i = start; i < fields.length; i++) {
            var n = parseInt(fields[i].value, 10);
            fields[i].value = (isNaN(n) ? 0 : n) + offset;
          }
        });
      });
  }

  // ------------------------------------------------------------------
  // Post page pool banners (Moebooru post/show_partials/_pool.html.erb +
  // Pool.remove_post / change_sequence / transfer_post). Remove hides the
  // banner in place; change rewrites the #pool-seq-N span; transfer reloads
  // (Moebooru reloads too — we may be on the parent or the child).
  // ------------------------------------------------------------------
  initPostPoolBanners();

  function initPostPoolBanners() {
    function csrfToken() {
      var m = document.cookie.match(/(?:^|; )csrftoken=([^;]*)/);
      return m ? decodeURIComponent(m[1]) : "";
    }
    function prettySequence(seq) {
      seq = seq || "0";
      return seq.charAt(0) >= "0" && seq.charAt(0) <= "9"
        ? "#" + seq : '"' + seq + '"';
    }
    function postPool(path, body, onSuccess) {
      var params = new URLSearchParams();
      Object.keys(body || {}).forEach(function (k) {
        params.append(k, body[k]);
      });
      fetch(path, {
        method: "POST",
        credentials: "same-origin",
        headers: {
          "Content-Type": "application/x-www-form-urlencoded;charset=UTF-8",
          "X-CSRFToken": csrfToken(),
          "X-Requested-With": "XMLHttpRequest"
        },
        body: params
      }).then(function (r) {
        return r.json().catch(function () { return {}; }).then(function (j) {
          return { ok: r.ok, json: j };
        });
      }).then(function (res) {
        if (!res.ok) {
          alert(res.json.reason || "Error");
          return;
        }
        onSuccess(res.json);
      }).catch(function () {
        alert("Error contacting server");
      });
    }
    Array.prototype.slice.call(document.querySelectorAll(".js-pool-remove"))
      .forEach(function (link) {
        link.addEventListener("click", function (e) {
          e.preventDefault();
          var poolId = link.getAttribute("data-pool");
          var postId = link.getAttribute("data-post");
          if (!confirm("Are you sure you want to remove this post from " +
              link.getAttribute("data-pool-name") + "?")) {
            return;
          }
          postPool("/pool/" + poolId + "/remove_post/" + postId + "/", null,
            function () {
              var banner = document.getElementById("pool" + poolId);
              if (banner) banner.parentNode.removeChild(banner);
            });
        });
      });
    Array.prototype.slice.call(document.querySelectorAll(".js-pool-change"))
      .forEach(function (link) {
        link.addEventListener("click", function (e) {
          e.preventDefault();
          var poolId = link.getAttribute("data-pool");
          var postId = link.getAttribute("data-post");
          var newSeq = prompt("Please enter the new page number:",
            link.getAttribute("data-sequence"));
          if (newSeq === null) return;
          if (newSeq.indexOf(" ") !== -1) {
            alert("Invalid page number");
            return;
          }
          postPool("/pool/" + poolId + "/change_sequence/" + postId + "/",
            { sequence: newSeq }, function (res) {
              var seq = document.getElementById("pool-seq-" + poolId);
              if (seq) seq.textContent = prettySequence(res.sequence);
            });
        });
      });
    Array.prototype.slice.call(document.querySelectorAll(".js-pool-transfer"))
      .forEach(function (link) {
        link.addEventListener("click", function (e) {
          e.preventDefault();
          if (!confirm("Are you sure you want to remove this post from " +
              link.getAttribute("data-pool-name") +
              " and add the parent post instead?")) {
            return;
          }
          postPool("/pool/" + link.getAttribute("data-pool") +
              "/transfer_post/" + link.getAttribute("data-post") + "/",
            null, function () {
              location.reload();
            });
        });
      });
  }

  // ------------------------------------------------------------------
  // Forum (Moebooru forum.js + _post.html.erb behaviors):
  //   * "Reply" subnav link toggles the hidden #reply box
  //   * Quote fetches the post JSON and appends a [quote] block to the
  //     reply box (nested quote blocks are stripped, as in Moebooru)
  //   * Preview POSTs the form's title/body to /forum/preview/ and
  //     renders the returned post block into #forum-preview
  // ------------------------------------------------------------------
  var forumReplyToggle = document.querySelector(".js-forum-reply-toggle");
  if (forumReplyToggle) {
    forumReplyToggle.addEventListener("click", function (e) {
      e.preventDefault();
      var box = document.getElementById("reply");
      if (box) box.style.display = box.style.display === "none" ? "block" : "none";
    });
  }

  Array.prototype.slice.call(document.querySelectorAll(".js-forum-quote"))
    .forEach(function (link) {
      link.addEventListener("click", function (e) {
        e.preventDefault();
        var postId = link.getAttribute("data-post");
        fetch("/forum/" + postId + "/", {
          credentials: "same-origin",
          headers: { "X-Requested-With": "XMLHttpRequest" }
        }).then(function (r) { return r.json(); })
          .then(function (resp) {
            var box = document.getElementById("reply");
            var ta = document.getElementById("forum_post_body");
            if (!box || !ta) return;
            var stripped = resp.body.replace(
              /\[quote\](?:.|\n|\r)+?\[\/quote\][\n\r]*/g, "");
            box.style.display = "block";
            ta.value += "[quote]" + resp.creator + " wrote:\n" +
              stripped + "\n[/quote]\n\n";
            ta.focus();
          }).catch(function () {
            alert("Quote unavailable");
          });
      });
    });

  Array.prototype.slice.call(document.querySelectorAll(".js-forum-preview"))
    .forEach(function (btn) {
      btn.addEventListener("click", function () {
        var form = btn.closest("form");
        var target = document.getElementById("forum-preview");
        if (!form || !target) return;
        target.innerHTML = "<em>Loading preview...</em>";
        var params = new URLSearchParams();
        var title = form.querySelector('input[name="forum_post[title]"]');
        var body = form.querySelector('textarea[name="forum_post[body]"]');
        if (title) params.append("forum_post[title]", title.value);
        if (body) params.append("forum_post[body]", body.value);
        var m = document.cookie.match(/(?:^|; )csrftoken=([^;]*)/);
        var csrf = m ? decodeURIComponent(m[1]) : "";
        fetch("/forum/preview/", {
          method: "POST",
          credentials: "same-origin",
          headers: {
            "Content-Type": "application/x-www-form-urlencoded;charset=UTF-8",
            "X-CSRFToken": csrf,
            "X-Requested-With": "XMLHttpRequest"
          },
          body: params
        }).then(function (r) {
          if (!r.ok) throw new Error("preview failed");
          return r.text();
        }).then(function (html) {
          target.innerHTML = html;
          target.style.display = "block";
        }).catch(function () {
          target.innerHTML = "<em>Preview unavailable.</em>";
          target.style.display = "block";
        });
      });
    });

  // ------------------------------------------------------------------
  // Artist edit form (Moebooru artist#preview): the Preview button POSTs
  // the notes to /artist/preview/ and renders the DText HTML into #preview.
  // ------------------------------------------------------------------
  Array.prototype.slice.call(document.querySelectorAll(".js-artist-preview"))
    .forEach(function (btn) {
      btn.addEventListener("click", function () {
        var form = btn.closest("form");
        var target = document.getElementById("preview");
        if (!form || !target) return;
        target.innerHTML = "<em>Loading preview...</em>";
        var body = form.querySelector('textarea[name="artist[notes]"]');
        var params = new URLSearchParams();
        params.append("artist[notes]", body ? body.value : "");
        var m = document.cookie.match(/(?:^|; )csrftoken=([^;]*)/);
        var csrf = m ? decodeURIComponent(m[1]) : "";
        fetch("/artist/preview/", {
          method: "POST",
          credentials: "same-origin",
          headers: {
            "Content-Type": "application/x-www-form-urlencoded;charset=UTF-8",
            "X-CSRFToken": csrf,
            "X-Requested-With": "XMLHttpRequest"
          },
          body: params
        }).then(function (r) {
          if (!r.ok) throw new Error("preview failed");
          return r.text();
        }).then(function (html) {
          target.innerHTML = html || "<em>(empty)</em>";
          target.style.display = "block";
        }).catch(function () {
          target.innerHTML = "<em>Preview unavailable.</em>";
          target.style.display = "block";
        });
      });
    });

    // ------------------------------------------------------------------
  // Vote — vanilla port of Moebooru classes/vote.js: the star widget
  // inline on the Statistics "Score:" line. Clicking a star sets the
  // vote (0 removes; 1 good / 2 great / 3 favourite), the "vote up"
  // label bumps the current vote by one (max 3), hovering previews the
  // label in the Rating line's .vote-desc span, and ` / 1 / 2 / 3 are
  // global shortcuts (Mousetrap: skipped while typing in a field).
  // POST /post/<id>/vote/ {score} responds {posts: [{score}], voted_by}
  // (Moebooru Post.batch_api_data + p.voted_by); the "Favorited by:"
  // list re-renders from voted_by["3"] (favorite.linkToUsers: 7 inline,
  // the rest behind "(N more)") and the Options panel's Add/Remove
  // from favourites links follow Post.init_add_to_favs (exactly one
  // visible; remove only at vote 3, where it re-sets the vote to 2).
  // The server renders the stars only for members — for anonymous
  // viewers the widget span is empty and the fav links redirect to
  // login (Moebooru User.run_login).
  // ------------------------------------------------------------------
  function voteCsrf() {
    var m = document.cookie.match(/(?:^|; )csrftoken=([^;]*)/);
    return m ? decodeURIComponent(m[1]) : "";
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
      if (r.status === 403) {
        var err = new Error("denied");
        err.status = 403;
        throw err;
      }
      if (!r.ok) throw new Error("vote failed");
      return r.json();
    });
  }
  function escapeHtml(s) {
    return String(s).replace(/[&<>"']/g, function (c) {
      return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c];
    });
  }

  var voteWidgets = $$(".standard-vote-widget");
  var bindVoteShortcuts = voteWidgets.length === 1 && !!document.getElementById("post-view");
  voteWidgets.forEach(function (voteWidget) {
    var votePostId = parseInt(voteWidget.getAttribute("data-post-id"), 10);
    var voteStars = $$(".star-off", voteWidget);
    var voteUp = $(".vote-up", voteWidget);
    var voteContainer = voteWidget.closest ? voteWidget.closest(".vote-container") : null;
    var voteDesc = (voteContainer && $(".vote-desc", voteContainer)) || $("#stats .vote-desc") || $(".vote-desc");
    var voteScoreEl = document.getElementById("post-score-" + votePostId);
    var voteIsMember = voteStars.length > 0;
    var voteState = {
      vote: parseInt(voteWidget.getAttribute("data-user-vote"), 10) || 0,
      score: voteScoreEl ? (parseInt(voteScoreEl.textContent, 10) || 0) : 0
    };
    var voteLabels = ["Remove vote", "Good", "Great", "Favorite"];

    // Moebooru Post.init_add_to_favs: exactly one of the two Options
    // panel links is visible (remove only once the vote is 3).
    function setFavsVisibility(vote) {
      if (!bindVoteShortcuts) return;
      var add = document.getElementById("add-to-favs");
      var rm = document.getElementById("remove-from-favs");
      if (add) add.style.display = vote < 3 ? "" : "none";
      if (rm) rm.style.display = vote >= 3 ? "" : "none";
    }

    function updateWidget(vote, targetScore) {
      voteState.vote = vote || 0;
      voteState.score = targetScore;
      voteStars.forEach(function (star) {
        var s = parseInt(star.getAttribute("data-star"), 10);
        star.classList.toggle("star-set-upto", s <= voteState.vote);
        star.classList.toggle("star-set-after", s > voteState.vote);
      });
      setFavsVisibility(voteState.vote);
      if (voteScoreEl) voteScoreEl.textContent = String(targetScore);
    }

    function setMouseover(targetStar) {
      if (targetStar && !targetStar.classList.contains("star")) {
        targetStar = targetStar.closest ? targetStar.closest(".star") : null;
      }
      if (!targetStar) {
        mouseout();
        return;
      }
      var targetScore = parseInt(targetStar.getAttribute("data-star"), 10);
      voteStars.forEach(function (star) {
        var s = parseInt(star.getAttribute("data-star"), 10);
        star.classList.toggle("star-hovered-upto", s <= targetScore);
        star.classList.toggle("star-hovered-after", s > targetScore);
        star.classList.toggle("star-hovered", s === targetScore);
        star.classList.toggle("star-unhovered", s !== targetScore);
      });
      if (voteDesc) voteDesc.textContent = voteLabels[targetScore];
    }

    function mouseout() {
      voteStars.forEach(function (star) {
        star.classList.remove("star-hovered", "star-unhovered", "star-hovered-after", "star-hovered-upto");
      });
      if (voteDesc) voteDesc.textContent = "";
    }

    function favoriteLink(name) {
      return '<a href="/user/' + encodeURIComponent(name) + '/">' + escapeHtml(name) + "</a>";
    }
    function linkToUsers(users) {
      users = users || [];
      if (users.length === 0) return "no one";
      var html = users.slice(0, 6).map(favoriteLink).join(", ");
      if (users.length > 6) {
        html += '<span id="remaining-favs" style="display: none;">, ' +
          users.slice(6).map(favoriteLink).join(", ") + "</span>";
        html += " <span>(<a href=\"#\" class=\"js-favorite--show-more\">" +
          (users.length - 6) + " more</a>)</span>";
      }
      return html;
    }

    function doVote(score) {
      if (!voteIsMember) {
        if (window.openLoginPopup) { window.openLoginPopup("login"); return; }
        window.location.href = "/login/?url=" +
          encodeURIComponent(window.location.pathname + window.location.search);
        return;
      }
      noteNotice("Voting...");
      castVote(votePostId, score).then(function (data) {
        updateWidget(score, data.posts && data.posts[0] ? data.posts[0].score : voteState.score);
        if (bindVoteShortcuts) {
          var fav = document.getElementById("favorited-by");
          if (fav && data.voted_by) {
            fav.innerHTML = linkToUsers((data.voted_by["3"] || []).map(function (u) {
              return u.name;
            }));
          }
        }
        noteNotice("Vote saved");
      }).catch(function (err) {
        if (err && err.status === 403) noteNotice("Error: Access Denied");
      });
    }

    voteStars.forEach(function (star) {
      star.addEventListener("click", function (e) {
        e.preventDefault();
        doVote(parseInt(star.getAttribute("data-star"), 10));
      });
      star.addEventListener("mouseover", function () { setMouseover(star); });
      star.addEventListener("mouseout", function () { mouseout(); });
    });
    if (voteUp) {
      voteUp.addEventListener("click", function (e) {
        e.preventDefault();
        if (voteState.vote < 3) doVote(voteState.vote + 1);
      });
    }
    if (bindVoteShortcuts) {
      var addFavs = $("#add-to-favs > a");
      var rmFavs = $("#remove-from-favs > a");
      if (addFavs) {
        addFavs.addEventListener("click", function (e) { e.preventDefault(); doVote(3); });
      }
      if (rmFavs) {
        rmFavs.addEventListener("click", function (e) { e.preventDefault(); doVote(2); });
      }
      document.addEventListener("keydown", function (e) {
        if (e.ctrlKey || e.metaKey || e.altKey) return;
        var t = e.target;
        if (t && (/^(input|textarea|select)$/i.test(t.tagName) || t.isContentEditable)) return;
        if (e.key === "`") doVote(0);
        else if (e.key === "1") doVote(1);
        else if (e.key === "2") doVote(2);
        else if (e.key === "3") doVote(3);
      });
    }
    updateWidget(voteState.vote, voteState.score);
  });

  // "Favourited by: ... (N more)" — expand the hidden remainder.
  document.addEventListener("click", function (e) {
    var more = e.target && e.target.closest ? e.target.closest(".js-favorite--show-more") : null;
    if (!more) return;
    e.preventDefault();
    var remaining = document.getElementById("remaining-favs");
    if (remaining) remaining.style.display = "inline";
    var holder = more.closest("span");
    if (holder) holder.style.display = "none";
  });

  // ------------------------------------------------------------------
  // Wiki edit form (Moebooru _edit_buttons.html.erb): the Preview button
  // POSTs the body to /wiki/preview/ and renders the returned DText HTML
  // into #wiki-view; Cancel goes back.
  // ------------------------------------------------------------------
  var wikiBody = document.getElementById("wiki_page_body");
  if (wikiBody) {
    var wikiView = document.getElementById("wiki-view");
    var previewBtn = document.querySelector(".js-wiki-preview");
    var cancelBtn = document.querySelector(".js-wiki-cancel");
    if (previewBtn) {
      previewBtn.addEventListener("click", function () {
        if (wikiView) wikiView.innerHTML = "<em>Loading preview...</em>";
        var m = document.cookie.match(/(?:^|; )csrftoken=([^;]*)/);
        var csrf = m ? decodeURIComponent(m[1]) : "";
        var params = new URLSearchParams();
        params.append("body", wikiBody.value);
        fetch("/wiki/preview/", {
          method: "POST",
          credentials: "same-origin",
          headers: {
            "Content-Type": "application/x-www-form-urlencoded;charset=UTF-8",
            "X-CSRFToken": csrf,
            "X-Requested-With": "XMLHttpRequest"
          },
          body: params
        }).then(function (r) {
          if (!r.ok) throw new Error("preview failed");
          return r.text();
        }).then(function (html) {
          if (wikiView) wikiView.innerHTML = html;
        }).catch(function () {
          if (wikiView) wikiView.innerHTML = "<em>Preview unavailable.</em>";
        });
      });
    }
    if (cancelBtn) {
      cancelBtn.addEventListener("click", function () { history.back(); });
    }
  }

  // ------------------------------------------------------------------
  // Wiki history (Moebooru wiki/history.html.erb inline script): the From
  // radio must be an OLDER version than the To radio (from < to).
  // ------------------------------------------------------------------
  var wikiHistoryForm = document.getElementById("wiki-history-form");
  if (wikiHistoryForm) {
    var fromSel = wikiHistoryForm.querySelector('input[name="from"]:checked');
    var toSel = wikiHistoryForm.querySelector('input[name="to"]:checked');
    var lastFrom = fromSel ? Number(fromSel.value) : NaN;
    var lastTo = toSel ? Number(toSel.value) : NaN;
    wikiHistoryForm.addEventListener("change", function (e) {
      var v = Number(e.target.value);
      if (e.target.name === "from") {
        if (!isNaN(lastTo) && v >= lastTo) {
          e.target.checked = false;
          var prev = wikiHistoryForm.querySelector(
            'input[name="from"][value="' + lastFrom + '"]');
          if (prev) prev.checked = true;
        } else {
          lastFrom = v;
        }
      } else if (e.target.name === "to") {
        if (!isNaN(lastFrom) && v <= lastFrom) {
          e.target.checked = false;
          var prev = wikiHistoryForm.querySelector(
            'input[name="to"][value="' + lastTo + '"]');
          if (prev) prev.checked = true;
        } else {
          lastTo = v;
        }
      }
    });
  }

  // ------------------------------------------------------------------
  // Tag completion — vanilla port of Moebooru's tag_completion.js +
  // tag_completion_box.js (yande.re's upload/edit tag widget).
  //
  // The server serves ONE compact "tag blob" (GET /tag/summary.json):
  //
  //     "1`artist-name` 0`1girl` 3`miku`hatsune-miku` ... "
  //
  // i.e. <type>`name`alias`alias...` with one space after EVERY entry
  // (tag names are [a-z0-9_]+, so backticks/spaces cannot occur inside
  // an entry). The blob is cached in localStorage under a version key;
  // every page injects the current server version
  // (body[data-tag-data-version]) so the widget either skips the fetch
  // entirely or revalidates with ?version=N ({"unchanged": true}).
  //
  // All completion runs LOCALLY — no per-keystroke round trips:
  //   * word prefix: "tag"  -> "tagme", "dont_tagme"
  //   * name swap:   "a_b"  -> "a..._b..." or "b..._a..."
  //   * fuzzy:       "tgm"  -> "t...g...m..." (ordered characters,
  //                   first char exact, fragments < 12 chars)
  // Recently used tags (also localStorage) match first, are bolded,
  // and can be removed from the box with their X link.
  // ------------------------------------------------------------------
  var TAG_DATA_FORMAT_VERSION = "1";
  var TAG_RECENT_MAX_SIZE = 1024 * 16;
  // index -> CSS class name (youjo Tag.TYPE_* numbering)
  var TAG_TYPE_NAMES = ["general", "artist", "", "copyright", "character", "circle", "faults"];

  function escapeRegex(s) {
    return s.replace(/[-/\\^$*+?.()|[\]{}]/g, "\\$&");
  }

  // "1`tagme`alias` " -> "tagme"
  function getTagFromString(tagString) {
    var m = tagString.match(/\d+`([^`]*)`.*/);
    if (m == null) throw new Error("Unparsable cached tag: '" + tagString + "'");
    return m[1];
  }

  // Like string.split, but every item ends in the separator:
  // "a b c " -> ["a", "b", "c"]. Throws if the final item doesn't.
  function splitData(str, separator) {
    var result = str.split(separator);
    if (result.length !== 0) {
      var resultEnd = result.pop();
      if (resultEnd !== '') throw new Error("String doesn't end in separator");
    }
    return result;
  }

  function joinData(items, separator) {
    return items.length === 0 ? '' : items.join(separator) + separator;
  }

  /**
   * Build the search regex for a fragment (tag_completion.js, verbatim
   * port). The blob's layout (digits, backticks, trailing space) means
   * each match is exactly one tag entry; capture 1 is the tag type.
   *   (\d+)          tag type
   *   [^ ]*`         skip to any backtick-delimited segment
   *   (part|part|...) word prefix | name swap | ordered chars
   *   [^`]*`[^ ]*    rest of the entry
   *   (space)        entry terminator
   */
  function createTagSearchRegex(tag, options) {
    var letters = tag.split('');
    var parts = [];
    var s = '(([^`]*_)?';
    for (var i = 0; i < letters.length; i++) s += escapeRegex(letters[i]);
    s += ')';
    parts.push(s);
    // "fir_las" matches both "first_last" and "last_first".
    var u = tag.indexOf('_');
    if (u !== -1) {
      var first = escapeRegex(tag.slice(0, u));
      var last = escapeRegex(tag.slice(u + 1));
      s = '(' + (first + '[^`]*_' + last) + '|' + (last + '[^`]*_' + first) + ')';
      parts.push(s);
    }
    if (!options.top_results_only && letters.length < 12) {
      s = '(';
      for (var j = 0; j < letters.length; j++) {
        s += escapeRegex(letters[j]);
        s += '[^`]*';
      }
      s += ')';
      parts.push(s);
    }
    var reString = '(\\d+)[^ ]*`(' + parts.join('|') + ')[^`]*`[^ ]* ';
    return new RegExp(reString, options.global ? 'g' : '');
  }

  function retrieveTagSearch(re, source, options) {
    var results = [];
    var maxResults = options.max_results != null ? options.max_results : 10;
    while (results.length < maxResults) {
      var m = re.exec(source);
      if (!m) break;
      var tag = m[0];
      if (tag.indexOf(':deletethistag:') !== -1) continue;
      if (results.indexOf(tag) === -1) results.push(tag);
    }
    return results;
  }

  // Contents matches (t*g*m -> tagme) rank below prefix/name matches.
  function reorderSearchResults(tag, results) {
    var re = createTagSearchRegex(tag, { top_results_only: true, global: false });
    var top = [], bottom = [];
    for (var i = 0; i < results.length; i++) {
      if (re.test(results[i])) top.push(results[i]);
      else bottom.push(results[i]);
    }
    return top.concat(bottom);
  }

  function createTagCompletion() {
    var ls = null;
    try { ls = window.localStorage; } catch (e) { ls = null; }
    function lsGet(k) { try { return ls ? ls.getItem(k) : null; } catch (e) { return null; } }
    function lsSet(k, v) { try { if (ls) ls.setItem(k, v); } catch (e) {} }
    function lsDel(k) { try { if (ls) ls.removeItem(k); } catch (e) {} }

    // If the cached data format is out of date, clear it.
    if (lsGet('tag_data_format') !== TAG_DATA_FORMAT_VERSION) {
      lsDel('tag_data');
      lsDel('tag_data_version');
      lsDel('recent_tags');
      lsSet('tag_data_format', TAG_DATA_FORMAT_VERSION);
    }
    // Recent tags are entirely local and small, so always load them.
    var state = {
      loading: false,
      loaded: false,
      tag_data: null,
      recent_tags: lsGet('recent_tags') || '',
      most_recent_tag_data_version: null,
      load_data_complete_callbacks: [],
      updates_deferred: false,
    };

    function init(serverVersion) {
      if (state.loaded) return;
      state.most_recent_tag_data_version = serverVersion;
    }

    /**
     * Load the blob (from localStorage, refetching only when stale).
     * Returns true if data is available now (even if an update is in
     * flight); onComplete fires when the data is current.
     */
    function load_data(onComplete) {
      if (state.loaded) {
        if (typeof onComplete === 'function') onComplete();
        return state.tag_data != null;
      }
      if (onComplete != null) state.load_data_complete_callbacks.push(onComplete);
      if (state.loading) return state.tag_data != null;
      state.loading = true;
      var complete = function () {
        state.loading = false;
        state.loaded = true;
        var callbacks = state.load_data_complete_callbacks;
        state.load_data_complete_callbacks = [];
        for (var i = 0; i < callbacks.length; i++) callbacks[i]();
      };
      var cachedData = lsGet('tag_data');
      var cachedVer = lsGet('tag_data_version');
      if (cachedData != null) {
        state.tag_data = cachedData;
        if (state.most_recent_tag_data_version == null ||
            cachedVer === String(state.most_recent_tag_data_version)) {
          complete();
          return state.tag_data != null;
        }
      }
      fetch('/tag/summary.json?version=' +
          encodeURIComponent(cachedVer || ''),
        { credentials: 'same-origin' })
        .then(function (r) {
          if (!r.ok) throw new Error('tag summary failed');
          return r.json();
        })
        .then(function (json) {
          if (json.unchanged) {
            state.tag_data = lsGet('tag_data');
          } else {
            state.tag_data = json.data;
            lsSet('tag_data', json.data);
            lsSet('tag_data_version', String(json.version));
          }
          complete();
        })
        .catch(function () { complete(); });
      return state.tag_data != null;
    }

    // Mark a tag as recently used (moved to the front of the list).
    function add_recent_tag(tag, typeName) {
      if (tag.indexOf(' ') !== -1 || tag.indexOf('`') !== -1) {
        throw new Error('Invalid recent tag: ' + tag);
      }
      remove_recent_tag(tag);
      var tagTypeIdx = TAG_TYPE_NAMES.indexOf(typeName || 'general');
      if (tagTypeIdx === -1) tagTypeIdx = 0;
      var entry = tagTypeIdx + '`' + tag + '` ';
      state.recent_tags = entry + state.recent_tags;
      if (state.recent_tags.length > TAG_RECENT_MAX_SIZE * 10 / 9) {
        var purgeAt = state.recent_tags.indexOf(' ', TAG_RECENT_MAX_SIZE);
        if (purgeAt !== -1) {
          state.recent_tags = state.recent_tags.slice(0, purgeAt + 1);
        }
      }
      lsSet('recent_tags', state.recent_tags);
    }

    function remove_recent_tag(tag) {
      var re = new RegExp('\\d`' + escapeRegex(tag) + '` ', 'g');
      state.recent_tags = state.recent_tags.replace(re, '');
      lsSet('recent_tags', state.recent_tags);
    }

    function lookupTagType(tag) {
      if (state.tag_data == null) return null;
      var m = state.tag_data.match('(\\d+)`' + escapeRegex(tag) + '`');
      return m ? (TAG_TYPE_NAMES[Number(m[1])] || 'general') : null;
    }

    // Record as recent everything in `tags` that isn't in `oldTags`
    // (oldTags null on the upload form = "all of them are new").
    function add_recent_tags_from_update(tags, oldTags) {
      var tagList = tags.split(' ');
      var oldList = oldTags != null ? oldTags.split(' ') : null;
      for (var i = 0; i < tagList.length; i++) {
        var tag = tagList[i];
        if (!tag || tag.indexOf('`') !== -1) continue;
        if (tag === 's' || tag === 'q' || tag === 'e') continue;   // rating shortcuts
        if (oldList && oldList.indexOf(tag) !== -1) continue;
        if (oldList == null && tag.indexOf(':') === -1 &&
            (!state.tag_data || state.tag_data.indexOf('`' + tag + '`') === -1)) {
          continue;
        }
        add_recent_tag(tag, lookupTagType(tag));
      }
    }

    function observe_tag_changes_on_submit(form, tagsField, oldTagsField) {
      form.addEventListener('submit', function () {
        add_recent_tags_from_update(
          tagsField.value, oldTagsField ? oldTagsField.value : null);
      });
    }

    /**
     * Complete a fragment. Returns
     *   [ [tag, ...], recentResultCount, [ [alias, ...], ... ], {tag: type} ]
     */
    function complete_tag(tag, options) {
      if (state.tag_data == null) throw new Error("Tag data isn't loaded");
      if (options == null) options = {};
      if (tag === '') return [[], 0, [], {}];
      var re = createTagSearchRegex(tag, { global: true });
      var recentResults = reorderSearchResults(tag,
        retrieveTagSearch(re, state.recent_tags, { max_results: 100 }));
      var mainResults = reorderSearchResults(tag,
        retrieveTagSearch(re, state.tag_data, { max_results: 100 }));
      var recentResultCount = recentResults.length;
      var results = recentResults.concat(mainResults);
      // Rating shortcuts (s/q/e) complete even though they're not tags.
      if (tag === 's' || tag === 'q' || tag === 'e') results.unshift('0`' + tag + '` ');
      results = results.slice(0,
        options.max_results != null ? options.max_results : 10);
      recentResultCount = Math.min(results.length, recentResultCount);
      var finalResults = [], finalAliases = [], tagTypes = {};
      for (var i = 0; i < results.length; i++) {
        var entry = results[i];
        var m = entry.match(/(\d+)`([^`]*)`(([^ ]*)`)? /);
        if (!m) throw new Error("Unparsable cached tag: '" + entry + "'");
        var t = m[2];
        var typeName = TAG_TYPE_NAMES[Number(m[1])] || 'general';
        var aliases = m[4] ? m[4].split('`') : [];
        tagTypes[t] = typeName;
        if (finalResults.indexOf(t) === -1) {
          finalResults.push(t);
          finalAliases.push(aliases);
        }
      }
      return [finalResults, recentResultCount, finalAliases, tagTypes];
    }

    return {
      init: init,
      load_data: load_data,
      add_recent_tag: add_recent_tag,
      remove_recent_tag: remove_recent_tag,
      observe_tag_changes_on_submit: observe_tag_changes_on_submit,
      complete_tag: complete_tag,
      get state() { return state; },
    };
  }

  function createCompletionBox() {
    var ret = document.createElement('div');
    ret.className = 'tag-completion-box';
    ret.tabIndex = -1;
    var types = document.createElement('ul');
    types.className = 'color-tag-types';
    ret.appendChild(types);
    return ret;
  }

  function ensureSharedCompletionBox(tagCompletion) {
    if (tagCompletion._sharedBox) return tagCompletion._sharedBox;
    var box = createCompletionBox();
    document.body.appendChild(box);
    box.style.display = 'none';
    tagCompletion._sharedBox = box;
    tagCompletion._activeBox = null;

    document.addEventListener('mousedown', function (event) {
      var active = tagCompletion._activeBox;
      if (!active) return;
      if (active.input_field.contains(event.target) || box.contains(event.target)) {
        return;
      }
      active.hide();
    });
    box.addEventListener('mouseover', function (event) {
      var active = tagCompletion._activeBox;
      if (!active) return;
      var li = event.target.closest ? event.target.closest('li.completed-tag') : null;
      if (li) active.focus_element(li);
    });
    box.addEventListener('click', function (event) {
      var active = tagCompletion._activeBox;
      if (!active) return;
      var li = event.target.closest ? event.target.closest('li') : null;
      if (!li) return;
      event.stopPropagation();
      if (event.target.classList &&
          event.target.classList.contains('remove-recent-tag')) {
        tagCompletion.remove_recent_tag(li.result_tag);
        active.update(true);
        return;
      }
      active.set_current_word(li.result_tag);
    });
    window.addEventListener('scroll', function () {
      if (tagCompletion._activeBox) tagCompletion._activeBox.hide();
    }, { passive: true });
    return box;
  }

  function TagCompletionBox(tagCompletion, inputField) {
    // Replace the word under the cursor. Shares one completion dropdown DOM
    // element and one global listener set across all tag fields on the page.
    this.input_field = inputField;
    this.last_value = inputField.value;
    this.rapid_backspaces_received = 0;
    this.updates_deferred = false;
    this.tag_completion = tagCompletion;
    inputField.setAttribute('autocomplete', 'off');
    this.completion_box = ensureSharedCompletionBox(tagCompletion);
    var self = this;

    var input_mouse = function () { self.update_deferred(); };
    inputField.addEventListener('mousedown', input_mouse);
    inputField.addEventListener('mouseup', input_mouse);
    inputField.addEventListener('input',
      function () { self.update_deferred(); });
    inputField.addEventListener('keydown',
      function (event) { self.input_keydown(event); }, true);
    this.shown = false;
    this.current_tag = null;
  }

  // Coalesce rapid keystrokes before running completion over the tag corpus.
  TagCompletionBox.prototype.update_deferred = function () {
    var self = this;
    clearTimeout(this.update_timer);
    this.update_timer = setTimeout(function () { self.update(); }, 120);
  };

  TagCompletionBox.prototype.input_keydown = function (event) {
    if (event.target !== this.input_field) return;
    var self = this;
    if (event.key === 'Backspace') {
      // Holding backspace to delete tags shouldn't stall the input with
      // completion work; defer after two rapid backspaces, run after 100ms.
      ++this.rapid_backspaces_received;
      clearTimeout(this.backspace_timeout);
      this.backspace_timeout = setTimeout(function () {
        self.rapid_backspaces_received = 0;
      }, 100);
      if (this.rapid_backspaces_received > 1) {
        this.updates_deferred = true;
        clearTimeout(this.defer_timeout);
        this.defer_timeout = setTimeout(function () {
          self.updates_deferred = false;
          self.update();
        }, 100);
      }
    }
    if (!this.shown) {
      this.update_deferred();
      return;
    }
    if (event.key === 'ArrowDown') {
      event.preventDefault();
      this.select_next(true);
    } else if (event.key === 'ArrowUp') {
      event.preventDefault();
      this.select_next(false);
    } else if (event.key === 'Escape') {
      event.preventDefault();
      this.hide();
    } else if (event.key === 'Enter') {
      var focused = this.completion_box.querySelector('.focused');
      if (focused) {
        event.preventDefault();
        this.set_current_word(focused.result_tag);
      } else {
        this.hide();
      }
    } else {
      // Printable keys: defer so the new character is in field.value.
      this.update_deferred();
    }
  };

  TagCompletionBox.prototype.focus_element = function (element) {
    var previous = this.completion_box.querySelector('.focused');
    if (previous) previous.classList.remove('focused');
    if (element) element.classList.add('focused');
  };

  TagCompletionBox.prototype.select_next = function (next) {
    var all = Array.prototype.slice.call(
      this.completion_box.querySelectorAll('li.completed-tag'));
    if (!all.length) return;
    var focused = this.completion_box.querySelector('.focused');
    var idx = focused ? all.indexOf(focused) : -1;
    var newFocus;
    if (next) {
      newFocus = idx === -1 ? all[0] : (all[idx + 1] || all[0]);
    } else {
      newFocus = idx === -1 ? all[0] : (all[idx - 1] || all[all.length - 1]);
    }
    this.focus_element(newFocus);
  };

  TagCompletionBox.prototype.show = function () {
    if (this.tag_completion._activeBox && this.tag_completion._activeBox !== this) {
      this.tag_completion._activeBox.shown = false;
    }
    this.tag_completion._activeBox = this;
    this.shown = true;
    var rect = this.input_field.getBoundingClientRect();
    this.completion_box.style.top =
      (rect.top + window.scrollY + this.input_field.offsetHeight) + 'px';
    this.completion_box.style.left = (rect.left + window.scrollX) + 'px';
    this.completion_box.style.minWidth = this.input_field.offsetWidth + 'px';
    this.completion_box.style.display = 'block';
  };

  TagCompletionBox.prototype.hide = function () {
    this.shown = false;
    this.current_tag = null;
    if (this.tag_completion._activeBox === this) {
      this.tag_completion._activeBox = null;
      this.completion_box.style.display = 'none';
    }
  };

  TagCompletionBox.prototype.get_input_word_offset = function (field) {
    // Moebooru splits on spaces only; the upload field is a textarea, so
    // treat newlines as boundaries too (one fragment per line).
    var text = field.value;
    var before = text.slice(0, field.selectionStart);
    var m = before.match(/[^ \n]*$/);
    var start = before.length - (m ? m[0].length : 0);
    var after = text.slice(field.selectionStart);
    var m2 = after.match(/^[^ \n]*/);
    var end = field.selectionStart + (m2 ? m2[0].length : 0);
    return { start: start, end: end };
  };

  TagCompletionBox.prototype.set_current_word = function (tag) {
    var offset = this.get_input_word_offset(this.input_field);
    var text = this.input_field.value;
    var before = text.substr(0, offset.start);
    var after = text.substr(offset.end);
    var tagText = tag;
    // If there's only whitespace after the tag, remove it; a single space
    // will be added below.
    if (/^ +$/.test(after)) after = '';
    if (after === '') tagText += ' ';
    this.input_field.value = before + tagText + after;
    // Cursor right after the inserted tag.
    var cursorPosition = before.length + tagText.length;
    this.input_field.selectionStart = this.input_field.selectionEnd = cursorPosition;
    this.tag_completion.add_recent_tag(tag, this.last_types[tag] || null);
    this.hide();
  };

  TagCompletionBox.prototype.update = function (force) {
    var self = this;
    if (this.updates_deferred && !force) return;
    if (this.tag_completion.state.tag_data == null) {
      // If this returns true, render with what we have. If it returns
      // false, force an update after the load completes (the data may
      // have changed) — but only if the fragment is still the same.
      var dataAvailable = this.tag_completion.load_data(function () {
        if (dataAvailable) return;
        self.current_tag = null;
        self.update();
      });
      if (!dataAvailable) return;
    }
    var offset = this.get_input_word_offset(this.input_field);
    var tag = this.input_field.value.substr(offset.start, offset.end - offset.start);
    if (tag === this.current_tag && !force) return;
    this.hide();
    // Don't update unless the contents changed, so arrow keys can still
    // navigate the box while it's open.
    if (this.last_value === this.input_field.value && !force) return;
    this.last_value = this.input_field.value;
    this.current_tag = tag;
    if (this.input_field.offsetWidth === 0 &&
        this.input_field.offsetHeight === 0) {
      return; // not visible
    }
    var res = this.tag_completion.complete_tag(tag);
    var tags = res[0];
    var recentResultCount = res[1];
    var tagAliases = res[2];
    this.last_types = res[3];
    if (tags.length === 0) return;
    // Only one result, and it's the word already typed: nothing to offer.
    if (tags.length === 1 && tags[0] === tag) return;
    this.show();
    var ul = this.completion_box.querySelector('ul');
    var frag = document.createDocumentFragment();
    for (var i = 0; i < tags.length; i++) {
      var li = document.createElement('li');
      li.className = 'completed-tag';
      li.textContent = tags[i];
      var aliases = tagAliases[i];
      if (aliases.length > 0) {
        var span = document.createElement('span');
        span.className = 'completed-tag-alias';
        span.textContent = aliases[0];
        li.appendChild(span);
      }
      li.className += ' tag-type-' + (this.last_types[tags[i]] || 'general');
      if (i < recentResultCount) {
        li.className += ' recent-tag';
        var a = document.createElement('a');
        a.className = 'remove-recent-tag';
        a.href = '#';
        a.textContent = 'X';
        li.appendChild(a);
      }
      li.result_tag = tags[i];
      frag.appendChild(li);
    }
    ul.textContent = '';
    ul.appendChild(frag);
    // Focus the first item.
    this.focus_element(ul.querySelector('li.completed-tag'));
  };

  // Wire the box to every tag field: #tags (sidebar search & /upload/),
  // #post_tags, #quick-edit-tags, #tag-script, and header search modal.
  var tagCompletion = createTagCompletion();
  var tdVersion = document.body.getAttribute('data-tag-data-version');
  if (tdVersion != null) tagCompletion.init(tdVersion);
  var tagFieldEls = [];
  ['tags', 'post_tags', 'quick-edit-tags', 'tag-script'].forEach(function (id) {
    var el = document.getElementById(id);
    if (el && tagFieldEls.indexOf(el) === -1) tagFieldEls.push(el);
  });
  $$('#main-menu .search-box input[name="tags"]').forEach(function (el) {
    if (tagFieldEls.indexOf(el) === -1) tagFieldEls.push(el);
  });
  for (var tfi = 0; tfi < tagFieldEls.length; tfi++) {
    var tagField = tagFieldEls[tfi];
    new TagCompletionBox(tagCompletion, tagField);
    var tagForm = tagField.closest ? tagField.closest('form') : null;
    if (tagForm) {
      tagCompletion.observe_tag_changes_on_submit(tagForm, tagField, null);
    }
  }

  // ------------------------------------------------------------------
  // Upload page extras (yande.re post#upload layout)
  //   * #parent — live parent-post preview in #parent-preview
  //   * #file — pre-upload similarity check (.similar-results) + focus #tags
  //   * #upload-form — XHR upload with progress bar & cancel when file chosen
  //   * .js-ack-deleted — AJAX POST acknowledge_new_deleted_posts
  // ------------------------------------------------------------------
  var parentInput = document.getElementById("parent");
  var parentBox = document.getElementById("parent-preview");
  if (parentInput && parentBox) {
    var ppTimer = null;
    var ppSeq = 0;

    function ppRender(post) {
      if (!post) {
        parentBox.innerHTML = "";
        return;
      }
      var wrap = document.createElement("div");
      wrap.className = "parent-post";
      var link = document.createElement("a");
      link.href = "/post/" + post.id + "/";
      var img = document.createElement("img");
      img.src = post.preview_url || "";
      img.width = post.preview_width || 150;
      img.height = post.preview_height || 150;
      img.alt = "post " + post.id;
      link.appendChild(img);
      wrap.appendChild(link);
      var meta = document.createElement("div");
      var idLink = document.createElement("a");
      idLink.href = "/post/" + post.id + "/";
      idLink.textContent = "post #" + post.id;
      meta.appendChild(idLink);
      if (post.tags) {
        var tags = document.createElement("div");
        tags.className = "parent-tags";
        tags.textContent = post.tags;
        meta.appendChild(tags);
      }
      wrap.appendChild(meta);
      parentBox.innerHTML = "";
      parentBox.appendChild(wrap);
    }

    function ppUpdate() {
      var id = (parentInput.value || "").trim();
      var seq = ++ppSeq;
      if (!/^\d{1,18}$/.test(id) || id === "0") {
        ppRender(null);
        return;
      }
      parentBox.innerHTML = '<em>loading…</em>';
      fetch("/post/index.json?tags=" + encodeURIComponent("id:" + id) +
        "&limit=1", { credentials: "same-origin" })
        .then(function (r) {
          if (!r.ok) throw new Error("preview failed");
          return r.json();
        })
        .then(function (data) {
          if (seq !== ppSeq) return;
          var posts = Array.isArray(data) ? data : ((data && data.posts) || []);
          ppRender(posts.length ? posts[0] : null);
        })
        .catch(function () {
          if (seq === ppSeq) ppRender(null);
        });
    }

    parentInput.addEventListener("input", function () {
      clearTimeout(ppTimer);
      ppTimer = setTimeout(ppUpdate, 300);
    });
    ppUpdate();
  }

  // Upload page: live pre-upload similarity check & XHR upload progress bar
  var uploadForm = document.getElementById("upload-form");
  if (uploadForm) {
    var fileInput = document.getElementById("file");
    var simSpan = document.getElementById("upload-similar-results");
    var progWrap = document.getElementById("progress");
    var progFill = progWrap ? progWrap.querySelector(".upload-progress-bar-fill") : null;
    var cancelBtn = document.getElementById("upload-cancel");
    var submitBtn = uploadForm.querySelector("button.submit, input.submit");
    var existsSpan = document.getElementById("post-exists");
    var existsLink = document.getElementById("post-exists-link");
    var errSpan = document.getElementById("post-upload-error");
    var activeXhr = null;

    if (fileInput) {
      fileInput.addEventListener("change", function () {
        var tagsArea = document.getElementById("tags");
        if (tagsArea) tagsArea.focus();
        var f = fileInput.files && fileInput.files[0];
        if (!f || !simSpan || !/^image\//.test(f.type || "")) {
          if (simSpan) { simSpan.style.display = "none"; simSpan.innerHTML = ""; }
          return;
        }
        simSpan.style.display = "";
        simSpan.textContent = "Checking for similar posts...";
        var fd = new FormData();
        fd.append("file", f);
        fetch("/post/similar.json", {
          method: "POST",
          credentials: "same-origin",
          headers: { "X-CSRFToken": getCookie("csrftoken") || "" },
          body: fd
        }).then(function (r) { return r.ok ? r.json() : null; }).then(function (data) {
          if (!data || !data.success) {
            simSpan.style.display = "none";
            return;
          }
          var matches = data.posts || [];
          if (!matches.length) {
            simSpan.textContent = "No similar posts found.";
          } else {
            simSpan.innerHTML = "";
            var a = document.createElement("a");
            a.href = data.search_id
              ? "/post/similar/?search_id=" + encodeURIComponent(data.search_id)
              : "/post/similar/";
            a.target = "_blank";
            a.textContent = matches.length + " similar post" + (matches.length === 1 ? "" : "s") + " found";
            simSpan.appendChild(a);
          }
        }).catch(function () {
          simSpan.style.display = "none";
        });
      });
    }

    if (cancelBtn) {
      cancelBtn.addEventListener("click", function () {
        if (activeXhr) { activeXhr.abort(); activeXhr = null; }
      });
    }

    uploadForm.addEventListener("submit", function (e) {
      var hasFile = fileInput && fileInput.files && fileInput.files.length > 0;
      if (!hasFile || typeof XMLHttpRequest === "undefined") return;
      e.preventDefault();
      if (existsSpan) existsSpan.style.display = "none";
      if (errSpan) errSpan.style.display = "none";
      if (progWrap) progWrap.style.display = "inline-block";
      if (progFill) progFill.style.width = "0%";
      if (cancelBtn) cancelBtn.style.display = "";
      if (submitBtn) submitBtn.disabled = true;

      var xhr = new XMLHttpRequest();
      activeXhr = xhr;
      xhr.open("POST", uploadForm.getAttribute("action") || location.pathname, true);
      xhr.setRequestHeader("Accept", "application/json");
      xhr.setRequestHeader("X-Requested-With", "XMLHttpRequest");
      xhr.setRequestHeader("X-CSRFToken", getCookie("csrftoken") || "");
      xhr.upload.onprogress = function (ev) {
        if (ev.lengthComputable && progFill) {
          progFill.style.width = Math.round((ev.loaded / ev.total) * 100) + "%";
        }
      };
      function resetUi() {
        activeXhr = null;
        if (progWrap) progWrap.style.display = "none";
        if (cancelBtn) cancelBtn.style.display = "none";
        if (submitBtn) submitBtn.disabled = false;
      }
      xhr.onabort = function () {
        resetUi();
        if (errSpan) { errSpan.textContent = "Upload cancelled."; errSpan.style.display = ""; }
      };
      xhr.onerror = function () {
        resetUi();
        if (errSpan) { errSpan.textContent = "Upload failed."; errSpan.style.display = ""; }
      };
      xhr.onload = function () {
        resetUi();
        var data = null;
        try { data = JSON.parse(xhr.responseText); } catch (err) {}
        if (data && data.success && data.location) {
          location.href = data.location;
          return;
        }
        if (data && data.post_id && data.location && existsSpan && existsLink) {
          existsLink.href = data.location;
          existsLink.textContent = "Post #" + data.post_id;
          existsSpan.style.display = "";
          return;
        }
        if (errSpan) {
          errSpan.textContent = (data && data.reason) || ("Upload failed (HTTP " + xhr.status + ").");
          errSpan.style.display = "";
        }
      };
      xhr.send(new FormData(uploadForm));
    });
  }

  // Acknowledge new deleted posts via POST
  $$(".js-ack-deleted").forEach(function (a) {
    a.addEventListener("click", function (e) {
      e.preventDefault();
      fetch("/post/acknowledge_new_deleted_posts.json", {
        method: "POST",
        credentials: "same-origin",
        headers: { "X-CSRFToken": getCookie("csrftoken") || "" }
      }).then(function () {
        var box = document.getElementById("posts-deleted-notice");
        if (box) box.style.display = "none";
      });
    });
  });

  // Moderation queue (/post/moderate/): row highlight, select all/invert, delete reason, vote down
  var moderateRoot = document.getElementById("post-moderate");
  if (moderateRoot) {
    function modHighlightRow(cb) {
      var tr = cb && cb.closest ? cb.closest("tr") : null;
      if (tr) tr.classList.toggle("highlight", !!cb.checked);
    }
    moderateRoot.addEventListener("change", function (e) {
      if (e.target && e.target.type === "checkbox") modHighlightRow(e.target);
    });
    $$("#post-moderate td.checkbox-cell").forEach(function (td) {
      td.addEventListener("click", function (e) {
        if (e.target && e.target.closest && e.target.closest("a, button, input, form")) return;
        var tr = td.closest("tr");
        var cb = tr ? tr.querySelector('input[type="checkbox"]') : null;
        if (cb) { cb.checked = !cb.checked; modHighlightRow(cb); }
      });
    });
    $$(".js-mod-select-all").forEach(function (btn) {
      btn.addEventListener("click", function () {
        $$(btn.getAttribute("data-group"), moderateRoot).forEach(function (cb) {
          cb.checked = true;
          modHighlightRow(cb);
        });
      });
    });
    $$(".js-mod-select-invert").forEach(function (btn) {
      btn.addEventListener("click", function () {
        $$(btn.getAttribute("data-group"), moderateRoot).forEach(function (cb) {
          cb.checked = !cb.checked;
          modHighlightRow(cb);
        });
      });
    });
    $$(".js-mod-delete").forEach(function (btn) {
      btn.addEventListener("click", function (e) {
        var reason = window.prompt("Enter a reason for deleting the selected posts:");
        if (reason === null) { e.preventDefault(); return; }
        var hidden = document.getElementById(btn.getAttribute("data-reason-input"));
        if (hidden) hidden.value = reason;
      });
    });
    $$(".js-mod-vote-clear").forEach(function (a) {
      a.addEventListener("click", function (e) {
        e.preventDefault();
        var pid = a.getAttribute("data-post-id");
        if (!pid) return;
        var body = new URLSearchParams();
        body.append("score", "0");
        fetch("/post/" + pid + "/vote/", {
          method: "POST",
          credentials: "same-origin",
          headers: {
            "X-CSRFToken": getCookie("csrftoken") || "",
            "X-Requested-With": "XMLHttpRequest"
          },
          body: body
        }).then(function (r) { return r.ok ? r.json() : null; }).then(function (data) {
          if (data && data.posts && data.posts[0]) {
            var sc = document.getElementById("post-score-" + pid);
            if (sc) sc.textContent = String(data.posts[0].score);
            blNotice("Vote updated.");
          }
        });
      });
    });
  }

  // ------------------------------------------------------------------
  // Avatar crop — vanilla port of Moebooru ImageCrop (Cropper.js):
  // app/javascript/src/classes/image_crop.js.
  //
  // The hidden inputs left/right/top/bottom hold the crop region as
  // fractions (0..1) of the image's natural size — Moebooru
  // User#set_avatar semantics, written to 4 decimal places like
  // cropperToForm. The box moves by dragging its body and resizes from
  // the 8 edge/corner handles. The live preview is the exact avatar the
  // server renders (UserProfile.avatar_render): the crop scaled so its
  // longest side is 125px, aspect preserved.
  // ------------------------------------------------------------------
  function initAvatarCrop() {
    var form = document.querySelector(".js-image-crop");
    if (!form) return;
    var stage = document.querySelector(".js-image-crop--stage");
    var image = document.querySelector(".js-image-crop--image");
    var box = document.querySelector(".js-image-crop--box");
    var preview = document.querySelector(".js-image-crop--preview");
    var submit = form.querySelector(".js-image-crop--submit");
    if (!stage || !image || !box) return;
    var inputs = {};
    ["left", "right", "top", "bottom"].forEach(function (c) {
      inputs[c] = form.querySelector('input[name="' + c + '"]');
    });
    if (!inputs.left || !inputs.right || !inputs.top || !inputs.bottom) return;

    var MAX = 125; // must match UserProfile.AVATAR_MAX_SIZE
    var MIN_PX = 8; // smallest box side, displayed px
    var region = { left: 0, top: 0, right: 0, bottom: 0 }; // fractions

    function regionValid(l, t, r, b) {
      return (
        l >= 0 && t >= 0 && r <= 1 && b <= 1 && t < b && l < r
      );
    }

    function applyPreview() {
      if (!preview) return;
      var W = image.naturalWidth;
      var H = image.naturalHeight;
      if (!W || !H) return;
      var cw = (region.right - region.left) * W;
      var ch = (region.bottom - region.top) * H;
      var scale = MAX / Math.max(cw, ch);
      preview.style.width = cw * scale + "px";
      preview.style.height = ch * scale + "px";
      preview.style.backgroundImage = 'url("' + image.src + '")';
      preview.style.backgroundSize = W * scale + "px " + H * scale + "px";
      preview.style.backgroundPosition =
        -region.left * W * scale + "px " + -region.top * H * scale + "px";
    }

    function applyBox() {
      box.style.left = region.left * 100 + "%";
      box.style.top = region.top * 100 + "%";
      box.style.width = (region.right - region.left) * 100 + "%";
      box.style.height = (region.bottom - region.top) * 100 + "%";
      // Moebooru cropperToForm: fractions to 4 decimal places.
      inputs.left.value = region.left.toFixed(4);
      inputs.right.value = region.right.toFixed(4);
      inputs.top.value = region.top.toFixed(4);
      inputs.bottom.value = region.bottom.toFixed(4);
      applyPreview();
    }

    function clampRegion(l, t, r, b) {
      var sw = stage.clientWidth || 1;
      var sh = stage.clientHeight || 1;
      var mf = MIN_PX / sw; // minimum width, as a fraction
      var mh = MIN_PX / sh; // minimum height, as a fraction
      l = Math.min(Math.max(0, l), 1 - mf);
      t = Math.min(Math.max(0, t), 1 - mh);
      r = Math.min(Math.max(mf, r), 1);
      b = Math.min(Math.max(mh, b), 1);
      if (r - l < mf) r = l + mf;
      if (b - t < mh) b = t + mh;
      if (r > 1) { r = 1; l = 1 - mf; }
      if (b > 1) { b = 1; t = 1 - mh; }
      return { left: l, top: t, right: r, bottom: b };
    }

    var drag = null;

    function onMove(e) {
      if (!drag) return;
      var dx = (e.clientX - drag.x) / (stage.clientWidth || 1);
      var dy = (e.clientY - drag.y) / (stage.clientHeight || 1);
      var l = drag.l, t = drag.t, r = drag.r, b = drag.b;
      if (drag.dir === "move") {
        var w = r - l, h = b - t;
        l = Math.min(Math.max(0, l + dx), 1 - w);
        t = Math.min(Math.max(0, t + dy), 1 - h);
        r = l + w;
        b = t + h;
      } else {
        if (drag.dir.indexOf("w") >= 0) l += dx;
        if (drag.dir.indexOf("e") >= 0) r += dx;
        if (drag.dir.indexOf("n") >= 0) t += dy;
        if (drag.dir.indexOf("s") >= 0) b += dy;
        var c = clampRegion(l, t, r, b);
        l = c.left; t = c.top; r = c.right; b = c.bottom;
      }
      region = { left: l, top: t, right: r, bottom: b };
      applyBox();
    }

    function onUp() {
      drag = null;
      window.removeEventListener("pointermove", onMove);
      window.removeEventListener("pointerup", onUp);
      // Moebooru focusSubmit: Enter re-submits the form after a crop.
      if (submit && submit.focus) submit.focus({ preventScroll: true });
    }

    function onDown(e, dir) {
      if (e.button !== 0) return;
      e.preventDefault();
      e.stopPropagation();
      drag = {
        l: region.left, t: region.top, r: region.right, b: region.bottom,
        x: e.clientX, y: e.clientY, dir: dir,
      };
      window.addEventListener("pointermove", onMove);
      window.addEventListener("pointerup", onUp);
    }

    box.addEventListener("pointerdown", function (e) {
      var h = e.target && e.target.closest
        ? e.target.closest(".image-crop__handle")
        : null;
      onDown(e, h ? h.getAttribute("data-dir") : "move");
    });
    image.addEventListener("dragstart", function (e) { e.preventDefault(); });

    function init() {
      var l = parseFloat(inputs.left.value) || 0;
      var t = parseFloat(inputs.top.value) || 0;
      var r = parseFloat(inputs.right.value) || 0;
      var b = parseFloat(inputs.bottom.value) || 0;
      if (regionValid(l, t, r, b)) {
        region = { left: l, top: t, right: r, bottom: b };
      } else {
        // Moebooru convertFormToCropper fallback (its default box is a
        // min/4 square at (base, base)): a centred min/2 square is the
        // same "no saved region" state with better framing.
        var W = image.naturalWidth, H = image.naturalHeight;
        var fw = Math.min(W, H) / 2 / W;
        var fh = Math.min(W, H) / 2 / H;
        region = {
          left: (1 - fw) / 2, top: (1 - fh) / 2,
          right: (1 + fw) / 2, bottom: (1 + fh) / 2,
        };
      }
      applyBox();
    }

    if (image.complete && image.naturalWidth) init();
    else image.addEventListener("load", init);
  }

  // ------------------------------------------------------------------
  // Dmail show page — Moebooru's js-dmail--expand / js-dmail--respond
  // toggles (server-rendered thread + reply form instead of the ajax
  // partial fetch).
  // ------------------------------------------------------------------
  function initDmail() {
    function toggle(id) {
      var el = document.getElementById(id);
      if (el) el.style.display = el.style.display === "none" ? "" : "none";
    }
    var expand = document.querySelector(".js-dmail--expand");
    if (expand) {
      expand.addEventListener("click", function (e) {
        e.preventDefault();
        toggle("previous-messages");
      });
    }
    var respond = document.querySelector(".js-dmail--respond");
    if (respond) {
      respond.addEventListener("click", function (e) {
        e.preventDefault();
        var box = document.getElementById("response");
        if (!box) return;
        var toInput = document.getElementById("dmail_to_name");
        var titleInput = document.getElementById("dmail_title");
        var bodyInput = document.getElementById("dmail_body");
        if (toInput && respond.dataset.dmailName) {
          toInput.value = respond.dataset.dmailName;
        }
        if (titleInput && !titleInput.value && respond.dataset.dmailTitle) {
          var t = respond.dataset.dmailTitle;
          titleInput.value = /^Re:\s/i.test(t) ? t : "Re: " + t;
        }
        if (bodyInput && !bodyInput.dataset.quoted) {
          var raw = respond.dataset.dmailBody || bodyInput.value || "";
          var stripped = raw.replace(/\[quote\](?:.|\n)+?\[\/quote\]\n*/gm, "").trim();
          var who = respond.dataset.dmailName || "You";
          if (stripped) {
            bodyInput.value = "[quote]" + who + " said:\n" + stripped + "\n[/quote]\n\n";
          }
          bodyInput.dataset.quoted = "1";
        }
        box.style.display = "";
        if (bodyInput) bodyInput.focus();
      });
    }
    // DText preview (Moebooru Ajax.Updater port): fetch the rendered
    // body into #dmail-preview-area without leaving the form.
    var previewBtn = document.getElementById("dmail-preview");
    if (previewBtn) {
      previewBtn.addEventListener("click", function () {
        var form = previewBtn.closest("form");
        var area = document.getElementById("dmail-preview-area");
        var body = form ? form.querySelector("#dmail_body") : null;
        if (!area || !body) return;
        area.innerHTML = "<em>Loading preview...</em>";
        fetch("/dmail/preview/?body=" + encodeURIComponent(body.value))
          .then(function (r) { return r.text(); })
          .then(function (html) { area.innerHTML = html; })
          .catch(function () { area.innerHTML = "<em>Preview failed</em>"; });
      });
    }
  }

  // ------------------------------------------------------------------
  // Inline images — vanilla port of Moebooru's InlineImage class
  // (app/javascript/src/classes/inline_image.js). The server appends
  // `InlineImage.register(id, data)` scripts to rendered DText (forum /
  // wiki / comment bodies referencing "image #N"); they run on
  // DOMContentLoaded, after this file has defined the global.
  // ------------------------------------------------------------------
  var InlineImage = {
    mouse_down: null,
    zoom_levels: [1.0, 1.5, 2.0, 4.0],

    get_zoom: function (level) {
      if (level >= 0) return this.zoom_levels[level];
      return 1 / this.zoom_levels[-level];
    },

    register: function (id, data) {
      var container = document.getElementById(id);
      if (!container) return;
      var self = this;
      data.html_id = id;
      container.inline_image = data;
      data.initted = false;
      data.expanded = false;
      data.toggled_from = null;
      data.current = -1;
      data.zoom_level = 0;

      var ui_html = "";
      if (data.images.length > 1) {
        data.images.forEach(function (image, idx) {
          var text = image.description;
          if (text === "") text = "#" + (idx + 1);
          text = text.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
          ui_html += "<a href='#' id='" + data.html_id + "-" + idx + "' class='select-image' onclick='InlineImage.show_image_no(\"" + data.html_id + "\", " + idx + "); return false;'>" + text + "</a>";
        });
      }
      ui_html += "<a href='#' class='select-image' onclick='InlineImage.zoom(\"" + data.html_id + "\", +1); return false;'>+</a>";
      ui_html += "<a href='#' class='select-image' onclick='InlineImage.zoom(\"" + data.html_id + "\", -1); return false;'>-</a>";
      ui_html += "<a href='#' id='" + data.html_id + "-zoom' class='select-image' onclick='InlineImage.zoom(\"" + data.html_id + "\", 0); return false;'>100%</a>";
      ui_html += "<a href='#' class='select-image' onclick='InlineImage.close(\"" + data.html_id + "\"); return false;'>Close</a>";
      ui_html += "<a href='/inline/" + data.id + "/edit/' class='select-image edit-link'>Image&nbsp;#" + data.id + "</a>";
      var ui = container.querySelector(".expanded-image-ui");
      if (ui) ui.innerHTML = ui_html;

      var thumb = container.querySelector(".inline-thumb");
      if (thumb) {
        thumb.addEventListener("click", function (e) {
          e.stopPropagation();
          self.expand(data.html_id);
        });
      }
      container.addEventListener("dblclick", function (e) { e.stopPropagation(); });
      var viewer_img = container.querySelector(".main-inline-image");
      if (viewer_img) {
        if (data.images.length > 1) viewer_img.classList.add("clickable");
        viewer_img.addEventListener("mousedown", function (e) {
          if (e.button !== 0) return;
          data.toggled_from = data.current;
          var idx = (data.current + 1) % data.images.length;
          self.show_image_no(data.html_id, idx);
          self.mouse_down = data;
          e.stopPropagation();
        });
      }
    },

    expand: function (id) {
      var container = document.getElementById(id);
      if (!container) return false;
      var data = container.inline_image;
      data.expanded = true;
      if (!data.initted) {
        data.initted = true;
        var img_html = "";
        data.images.forEach(function (image, idx) {
          var src = image.sample_width ? image.sample_url : image.file_url;
          img_html += "<img src='" + src + "' id='" + data.html_id + "-img-" + idx + "' style='display: none;'>";
        });
        var viewer_img = container.querySelector(".main-inline-image");
        if (viewer_img) viewer_img.innerHTML = img_html;
      }
      var thumb = container.querySelector(".inline-thumb");
      if (thumb) thumb.style.display = "none";
      this.show_image_no(data.html_id, 0);
      var expanded = container.querySelector(".expanded-image");
      if (expanded) expanded.style.display = "";
      return false;
    },

    close: function (id) {
      var container = document.getElementById(id);
      if (!container) return false;
      var data = container.inline_image;
      data.expanded = false;
      var expanded = container.querySelector(".expanded-image");
      if (expanded) expanded.style.display = "none";
      var thumb = container.querySelector(".inline-thumb");
      if (thumb) thumb.style.display = "inline";
      return false;
    },

    show_image_no: function (id, idx) {
      var container = document.getElementById(id);
      if (!container) return;
      var data = container.inline_image;
      var image = data.images[idx];
      var zoom = this.get_zoom(data.zoom_level);
      var width = image.sample_width ? image.sample_width : image.width;
      var height = image.sample_height ? image.sample_height : image.height;
      width = Math.round(width * zoom);
      height = Math.round(height * zoom);
      if (data.current !== idx) {
        var old_img = document.getElementById(data.html_id + "-img-" + data.current);
        if (old_img) old_img.style.display = "none";
      }
      var img = document.getElementById(data.html_id + "-img-" + idx);
      if (img) {
        img.width = width;
        img.height = height;
        img.style.display = "";
      }
      if (data.current !== idx) {
        var new_button = document.getElementById(data.html_id + "-" + idx);
        if (new_button) new_button.classList.add("selected-image-tab");
        var old_button = document.getElementById(data.html_id + "-" + data.current);
        if (old_button) old_button.classList.remove("selected-image-tab");
        data.current = idx;
      }
    },

    zoom: function (id, dir) {
      var container = document.getElementById(id);
      if (!container) return false;
      var data = container.inline_image;
      if (dir === 0) data.zoom_level = 0;
      else data.zoom_level += dir;
      if (data.zoom_level > this.zoom_levels.length - 1) data.zoom_level = this.zoom_levels.length - 1;
      if (data.zoom_level < -this.zoom_levels.length + 1) data.zoom_level = -this.zoom_levels.length + 1;
      var zoom_id = document.getElementById(id + "-zoom");
      if (zoom_id) zoom_id.textContent = Math.round(this.get_zoom(data.zoom_level) * 100) + "%";
      this.show_image_no(id, data.current);
      return false;
    },
  };
  window.InlineImage = InlineImage;

  // Moebooru InlineImage.init: mouseup may land on a different element
  // than the mousedown, so restore the previous image globally.
  document.addEventListener("mouseup", function (e) {
    if (e.button !== 0) return;
    var data = InlineImage.mouse_down;
    if (data == null) return;
    InlineImage.mouse_down = null;
    InlineImage.show_image_no(data.html_id, data.toggled_from);
    data.toggled_from = null;
  });

  // ------------------------------------------------------------------
  // Inline edit page — Moebooru's show_post_add / show_edit_desc /
  // show_edit_inline_desc / orderShift (edit.html.erb inline scripts).
  // ------------------------------------------------------------------
  window.show_post_add = function () {
    var add = document.getElementById("post-add");
    if (add) add.style.display = "";
    var button = document.getElementById("post-add-button");
    if (button) button.style.display = "none";
  };
  window.show_edit_desc = function () {
    var edit = document.getElementById("inline-description-edit");
    var shown = document.getElementById("inline-description");
    if (edit) edit.style.display = "";
    if (shown) shown.style.display = "none";
    var ta = document.querySelector("#inline-description-edit textarea");
    if (ta) ta.focus();
  };
  window.show_edit_inline_desc = function (id) {
    var link = document.getElementById("image-description-" + id);
    var edit = document.getElementById("image-description-edit-" + id);
    if (link) link.style.display = "none";
    if (edit) edit.style.display = "";
    var input = edit ? edit.querySelector("input") : null;
    if (input) input.focus();
  };
  // Moebooru orderShift: swap the two entries' hidden sequence values and
  // move the DOM nodes (the server renumbers on save).
  window.orderShift = function (id, direction) {
    var first_image = document.getElementById("inline-" + id);
    var second_image;
    if (direction > 0) {
      second_image = first_image ? first_image.nextElementSibling : null;
    } else {
      second_image = first_image;
      first_image = first_image ? first_image.previousElementSibling : null;
    }
    if (!first_image || !second_image) return false;
    var a = first_image.querySelector(".inline-sequence");
    var b = second_image.querySelector(".inline-sequence");
    if (!a || !b) return false;
    var swap = a.value;
    a.value = b.value;
    b.value = swap;
    var parent = second_image.parentNode;
    parent.removeChild(second_image);
    parent.insertBefore(second_image, first_image);
    return false;
  };

  // ------------------------------------------------------------------
  // Hidden Posts — Moebooru post.js init_blacklisted / apply_blacklists /
  // blacklists_update_disabled / blacklist_add_commit. The tag blacklist
  // is applied CLIENT-side (Moebooru post#index has no blacklist filter):
  // every grid cell on the post index and the image-search page starts
  // .javascript-hide — the rule is injected by a script in <head> (see
  // base.html), so it only takes effect while JS runs — and the matching
  // cells keep it. A line matches when the post has ALL of its plain
  // tokens and NONE of its '-' tokens, checked against Moebooru's
  // match_tags (the post's tags plus the rating:/status: metas, carried
  // in the cell's data-tags).
  // ------------------------------------------------------------------
  var blBlacklists = [];
  var blDisabled = {};
  var blCurrent = null;
  var blHideInactive = true;
  var blCountText = null;
  var blExcludeId = null;
  var blNoticeTimer = null;

  function blCsrf() {
    var m = document.cookie.match(/(?:^|; )csrftoken=([^;]*)/);
    return m ? decodeURIComponent(m[1]) : "";
  }

  function blNotice(msg) {
    // Moebooru Notice#show: the floating #notice-container, auto-hides
    // after 5 seconds.
    var container = document.getElementById("notice-container");
    var el = document.getElementById("notice");
    if (!container || !el) return;
    el.textContent = msg;
    container.style.display = "";
    clearTimeout(blNoticeTimer);
    blNoticeTimer = setTimeout(function () {
      container.style.display = "none";
    }, 5000);
  }

  function blNeedLogin() {
    // Moebooru wraps these actions in User.run_login (login popup); youjo
    // renders the Add link as a plain /login/ link for anonymous users.
    var a = document.querySelector("#blacklisted-tag-add a.text-button");
    return !!a && (a.getAttribute("href") || "").indexOf("/login/") === 0;
  }

  function blLoginRedirect() {
    location.href = "/login/?url=" +
      encodeURIComponent(location.pathname + location.search);
  }

  function blModify(add, remove, success) {
    // Moebooru user.js modify_blacklist: $.ajax POST
    // /user/modify_blacklist.json with add[]/remove[] arrays.
    var params = new URLSearchParams();
    (add || []).forEach(function (t) { params.append("add[]", t); });
    (remove || []).forEach(function (t) { params.append("remove[]", t); });
    fetch("/user/modify_blacklist.json", {
      method: "POST",
      credentials: "same-origin",
      headers: {
        "Content-Type": "application/x-www-form-urlencoded;charset=UTF-8",
        "X-CSRFToken": blCsrf(),
        "X-Requested-With": "XMLHttpRequest"
      },
      body: params
    }).then(function (r) {
      if (!r.ok) throw new Error("http " + r.status);
      return r.json();
    }).then(success).catch(function () {
      blNotice("Error: unknown error");
    });
  }

  function ensureJsHideStyle() {
    if (document.getElementById("js-hide-style")) return;
    var style = document.createElement("style");
    style.type = "text/css";
    style.id = "js-hide-style";
    style.appendChild(document.createTextNode(".javascript-hide { display: none !important; }"));
    document.head.appendChild(style);
  }

  function getCachedTagSet(el) {
    var raw = el.getAttribute("data-tags") || "";
    if (el._cachedTagsRaw === raw && el._cachedTagSet) return el._cachedTagSet;
    var set = new Set();
    var parts = raw.split(/\s+/);
    for (var k = 0; k < parts.length; k++) {
      if (parts[k]) set.add(parts[k]);
    }
    el._cachedTagsRaw = raw;
    el._cachedTagSet = set;
    return set;
  }

  function blApply() {
    var i, j, b, li, tagSet, hasTag, blacklisted, hidden, count;
    for (i = 0; i < blBlacklists.length; i++) blBlacklists[i].hits = 0;
    count = 0;
    var items = document.querySelectorAll("li[id^=p][data-tags]");
    if (blBlacklists.length === 0) {
      // Fast-path: no active blacklist rules -> just reveal items without
      // splitting data-tags strings on every cell.
      for (i = 0; i < items.length; i++) {
        items[i].classList.remove("javascript-hide");
      }
    } else {
      for (i = 0; i < items.length; i++) {
        li = items[i];
        tagSet = getCachedTagSet(li);
        hasTag = function (t) { return tagSet.has(t); };
        blacklisted = [];
        // Moebooru skips blacklist_options.exclude (the image-search source).
        if (li.id.slice(1) !== String(blExcludeId)) {
          for (j = 0; j < blBlacklists.length; j++) {
            b = blBlacklists[j];
            if (b.require.every(hasTag) && !b.exclude.some(hasTag)) {
              b.hits++;
              if (!blDisabled[b.tags.join(",")]) blacklisted.push(b);
            }
          }
        }
        hidden = blacklisted.length > 0;
        count += hidden ? 1 : 0;
        if (hidden) li.classList.add("javascript-hide");
        else li.classList.remove("javascript-hide");
      }
      if (count > 0) ensureJsHideStyle();
    }
    if (blCountText) blCountText.textContent = String(count);
    var notice = document.getElementById("blacklisted-notice");
    if (notice) notice.style.display = count > 0 ? "" : "none";
    return count;
  }

  function blUpdateDisabled() {
    var i, b;
    for (i = 0; i < blBlacklists.length; i++) {
      b = blBlacklists[i];
      if (!b.a) continue;
      if (blDisabled[b.tags.join(",")] || b.hits === 0) {
        b.a.classList.add("blacklisted-tags-disabled");
      } else {
        b.a.classList.remove("blacklisted-tags-disabled");
      }
    }
  }

  function blInit(options) {
    // Moebooru: blacklist_options = Object.extend({replace: false,
    // exclude: null}, options) — the re-inits after add/delete pass no
    // options, so exclude resets to null (as in Moebooru).
    blExcludeId = options && options.exclude != null ? options.exclude : null;
    var i, j, entries, s, tags, b, li;
    entries = blCurrent;
    if (!entries) {
      var src = document.getElementById("user-blacklisted-tags");
      entries = src ? JSON.parse(src.textContent) : [];
    }
    blBlacklists = [];
    for (i = 0; i < entries.length; i++) {
      // Moebooru: a run-together rating meta ("rating:eloli") is the meta
      s = String(entries[i]).replace(/(rating:[qes])\w+/, "$1");
      tags = s.match(/\S+/g);
      if (!tags) continue;
      b = {
        tags: tags,
        original: entries[i],
        require: [],
        exclude: [],
        hits: 0,
        a: null
      };
      for (j = 0; j < tags.length; j++) {
        if (tags[j].charAt(0) === "-") b.exclude.push(tags[j].slice(1));
        else b.require.push(tags[j]);
      }
      blBlacklists.push(b);
    }
    blCountText = document.getElementById("blacklist-count");
    if (blCountText) blCountText.textContent = "";
    blApply();
    var sidebar = document.getElementById("blacklisted-sidebar");
    if (sidebar) sidebar.style.display = "";
    var list = document.getElementById("blacklisted-list");
    if (list) {
      while (list.firstChild) list.removeChild(list.firstChild);
      blBlacklists.sort(function (a, c) {
        if (a.hits === 0 && c.hits > 0) return 1;
        if (a.hits > 0 && c.hits === 0) return -1;
        return a.tags.join(" ").localeCompare(c.tags.join(" "));
      });
      var inactiveHidden = 0;
      for (i = 0; i < blBlacklists.length; i++) {
        b = blBlacklists[i];
        if (blHideInactive && !b.hits) {
          inactiveHidden++;
          continue;
        }
        li = document.createElement("li");
        li.className = "blacklisted-tags";
        li.style.position = "relative";
        var del = document.createElement("a");
        del.style.position = "absolute";
        del.style.left = "-0.75em";
        del.href = "#";
        del.textContent = "\u2298"; // ⊘
        (function (tag) {
          del.addEventListener("click", function (event) {
            if (blNeedLogin()) { blLoginRedirect(); return; }
            event.preventDefault();
            blModify([], [tag], function (resp) {
              blNotice("Unblacklisted \"" + tag + "\"");
              blCurrent = resp.result;
              blInit();
            });
          });
        })(b.original);
        li.appendChild(del);
        li.appendChild(document.createTextNode("\u00BB "));
        var a = document.createElement("a");
        b.a = a;
        a.href = "#";
        a.className = "no-focus-outline";
        if (!b.hits) {
          a.classList.add("blacklisted-tags-disabled");
        } else {
          (function (key) {
            a.addEventListener("click", function (event) {
              blDisabled[key] = !blDisabled[key];
              blApply();
              blUpdateDisabled();
              event.preventDefault();
            });
          })(b.tags.join(","));
        }
        a.appendChild(document.createTextNode(b.tags.join(" ")));
        li.appendChild(a);
        li.appendChild(document.createTextNode(" "));
        var span = document.createElement("span");
        span.className = "post-count";
        if (b.hits > 0) {
          span.appendChild(document.createTextNode("(" + b.hits + ")"));
        }
        li.appendChild(span);
        list.appendChild(li);
      }
      // Moebooru: "» Show all blacklists" while inactive entries are hidden.
      if (blHideInactive && inactiveHidden > 0) {
        li = document.createElement("li");
        li.className = "no-focus-outline";
        li.id = "blacklisted-tag-show-all";
        var all = document.createElement("a");
        all.href = "#";
        all.className = "no-focus-outline";
        all.addEventListener("click", function (event) {
          event.preventDefault();
          var el = document.getElementById("blacklisted-tag-show-all");
          if (el) el.style.display = "none";
          blHideInactive = false;
          blInit();
        });
        all.appendChild(document.createTextNode("\u00BB Show all blacklists"));
        li.appendChild(all);
        li.appendChild(document.createTextNode(" "));
        list.appendChild(li);
      }
    }
    blUpdateDisabled();
  }

  window.blacklistAddCommit = function () {
    // Moebooru Post.blacklist_add_commit (bound to the form submit and
    // the Add link).
    var input = document.getElementById("add-blacklist");
    var tag = input ? input.value : "";
    if (tag === "") return;
    input.value = "";
    if (blNeedLogin()) { blLoginRedirect(); return; }
    blModify([tag], [], function (resp) {
      blNotice("Blacklisted \"" + tag + "\"");
      blCurrent = resp.result;
      blInit();
    });
  };

  if (document.getElementById("blacklisted-sidebar") || document.querySelector("li.javascript-hide[data-tags]")) {
    // Moebooru _posts.html.erb: Post.init_blacklisted(blacklist_options);
    // on the image-search page blacklist_options.exclude is @search_id
    // (the saved-search id of an uploaded source, if any).
    var blGrid = document.getElementById("similar-results");
    blInit({
      exclude: blGrid ? blGrid.getAttribute("data-blacklist-exclude") : null
    });
    var blForm = document.getElementById("blacklisted-tag-add");
    if (blForm) {
      // Moebooru post/_blacklists.html.erb binds the form submit to
      // Post.blacklist_add_commit().
      blForm.addEventListener("submit", function (e) {
        e.preventDefault();
        window.blacklistAddCommit();
      });
    }
  }

  /* ====================================================================
     Moebooru menu — ports of menu.js + menu_dropdown.js +
     menu_drag_drop.js + init.cookie.js (the has-mail part):
       * data-controller → .current-menu highlight + .help-item reveal
       * mod_pending cookie → "Moderate (N)" (.bolded)
       * #forum-posts-latest / #forum-post-last-read-at JSON scripts →
         forum submenu topics, #forum-link.forum-update, Mark All Read
       * .search-link click → modal search box (esc / outside hides)
       * .submenu-button click → submenu toggle; outside click hides
       * drag a top menu link into/ across menus, release over a submenu
         item to follow it (middle drag → new tab)
       * has_mail cookie → #has-mail-notice
     ==================================================================== */

  // Moebooru menu.js#syncForumMenu: rebuild the li.forum topic links from
  // the JSON scripts; first topic newer than the read marker → badge.
  function mmSyncForumMenu(reload) {
    var menu = document.getElementById("main-menu");
    if (!menu) return;
    var submenu = menu.querySelector("li.forum ul.submenu");
    var latestScript = document.getElementById("forum-posts-latest");
    var lastReadScript = document.getElementById("forum-post-last-read-at");
    if (!submenu || !latestScript || !lastReadScript) return;
    if (reload) {
      // Moebooru: $.get('/forum.json', { latest: 1 }) then re-sync.
      fetch("/forum/?latest=1", { headers: { "Accept": "application/json" } })
        .then(function (r) { return r.json(); })
        .then(function (items) {
          latestScript.textContent = JSON.stringify(items);
          mmSyncForumMenu(false);
        });
      return;
    }
    var items;
    try { items = JSON.parse(latestScript.textContent); } catch (e) { items = []; }
    var lastRead;
    try { lastRead = JSON.parse(lastReadScript.textContent); } catch (e) { lastRead = ""; }
    var start = submenu.querySelector(".forum-items-start");
    if (start) {
      // Moebooru: forum_items_start.nextAll().remove() (reset topics) +
      // .show() (jQuery sets the element's natural display: list-item).
      while (start.nextElementSibling) start.nextElementSibling.remove();
      start.style.display = "list-item";
    }
    if (items.length > 0) {
      var frag = document.createDocumentFragment();
      items.forEach(function (t) {
        var li = document.createElement("li");
        var a = document.createElement("a");
        a.href = "/forum/" + t.id + "/?page=" + t.pages;
        a.textContent = t.title;
        a.title = t.title;
        if (t.updated_at > lastRead) a.className = "unread-topic";
        li.appendChild(a);
        frag.appendChild(li);
      });
      submenu.appendChild(frag);
      var forumLink = document.getElementById("forum-link");
      var markAll = document.getElementById("forum-mark-all-read");
      if (items[0].updated_at > lastRead) {
        if (forumLink) forumLink.classList.add("forum-update");
        if (markAll) markAll.style.display = "inline";
      } else {
        if (forumLink) forumLink.classList.remove("forum-update");
        if (markAll) markAll.style.display = "none";
      }
    }
  }

  // Moebooru utils/forum.js#markAllRead (menu.js binds #forum-mark-all-read).
  function mmMarkAllRead() {
    fetch("/forum/mark_all_read/", {
      method: "POST",
      credentials: "same-origin",
      headers: {
        "Accept": "application/json",
        "X-CSRFToken": getCookie("csrftoken") || ""
      }
    })
      .then(function (r) {
        if (!r.ok || r.redirected) return;
        var lastReadScript = document.getElementById("forum-post-last-read-at");
        if (lastReadScript) lastReadScript.textContent = JSON.stringify(new Date().toISOString());
        $$("span.forum-topic.unread-topic").forEach(function (el) {
          el.classList.remove("unread-topic");
        });
        $$(".forum-update").forEach(function (el) {
          el.classList.remove("forum-update");
        });
        mmSyncForumMenu(true);
        blNotice("Marked all topics as read.");
      });
  }

  // Moebooru menu.js#showSearchBox: hide the submenus, show the menu's
  // search box as a modal with a focused input; esc or an outside
  // mousedown hides it.
  function mmShowSearchBox(elem) {
    var submenu = elem.closest(".submenu");
    var searchBox = submenu
      ? submenu.parentElement.querySelector(":scope > ul.search-box")
      : null;
    if (!searchBox) return;
    var input = searchBox.querySelector('input[type="text"]');
    var docClick = function (e) {
      // Moebooru: hide unless the click is inside (or on) .is_modal.
      if (!(e.target && e.target.closest && e.target.closest(".is_modal"))) hide();
    };
    var onKey = function (e) {
      if (e.key === "Escape") hide(); // Moebooru: Mousetrap.bind('esc', hide)
    };
    function hide() {
      searchBox.style.display = "none";
      searchBox.classList.remove("is_modal");
      if (input) input.classList.remove("mousetrap");
      document.removeEventListener("mousedown", docClick, true);
      document.removeEventListener("keydown", onKey, true);
    }
    $$(".submenu").forEach(function (s) { s.style.display = "none"; });
    searchBox.style.display = "block";
    searchBox.classList.add("is_modal");
    if (input) {
      input.classList.add("mousetrap");
      input.focus();
    }
    document.addEventListener("mousedown", docClick, true);
    document.addEventListener("keydown", onKey, true);
  }

  function initMenu() {
    var menu = document.getElementById("main-menu");
    if (!menu) return;

    // Moebooru menu.js#setHighlight / #showHelpItem.
    var ctrl = menu.getAttribute("data-controller") || "";
    if (ctrl) {
      $$("#main-menu > ul > li." + ctrl).forEach(function (li) {
        li.classList.add("current-menu");
      });
      $$("#main-menu .help-item." + ctrl).forEach(function (a) {
        a.style.display = "inline"; // jQuery .show() => natural display
      });
    }

    // Moebooru menu.js#setPostModerateCount (mod_pending cookie).
    var pending = parseInt(getCookie("mod_pending"), 10);
    if (pending > 0) {
      var modLink = document.querySelector("#main-menu .moderate");
      if (modLink) {
        modLink.textContent = modLink.textContent + " (" + pending + ")";
        modLink.classList.add("bolded");
      }
    }

    mmSyncForumMenu(false);

    // Moebooru menu.js binds: #login-link (opens the login popup via
    // User.run_login — youjo has no popup, the link just navigates),
    // #forum-mark-all-read, and #main-menu .search-link.
    var markAll = document.getElementById("forum-mark-all-read");
    if (markAll) {
      markAll.addEventListener("click", function (e) {
        e.preventDefault();
        mmMarkAllRead();
      });
    }
    $$("#main-menu .search-link").forEach(function (a) {
      a.addEventListener("click", function (e) {
        e.preventDefault();
        mmShowSearchBox(a);
      });
    });
  }

  // Order matters (Moebooru loads menu.js before menu_drag_drop.js):
  // initialize the menu first so the drag-drop class captures the
  // forum topic links that mmSyncForumMenu injects.
  initMenu();

  // Moebooru menu_dropdown.js: the ▢ button toggles its menu's submenu;
  // clicking anywhere else (outside the open button) hides it.
  (function initMenuDropdown() {
    var current = { link: null, menu: null };
    function hide() {
      if (!current.menu) return;
      current.menu.style.display = "none";
      current = { link: null, menu: null };
    }
    document.addEventListener("click", function (e) {
      var btn = e.target && e.target.closest ? e.target.closest(".submenu-button") : null;
      if (btn) {
        e.preventDefault();
        var openLink = current.link;
        hide();
        if (openLink === btn) return;
        var sub = btn.parentElement.querySelector(":scope > ul.submenu");
        if (!sub) return;
        sub.style.display = "block";
        current = { link: btn, menu: sub };
        return;
      }
      // Moebooru onDocumentClick: keep open only when the click target
      // is inside the open button.
      if (current.link && e.target && current.link.contains(e.target)) return;
      hide();
    });
  })();

  // Moebooru menu_drag_drop.js: mousedown on a top menu link arms a
  // drag; leaving the link opens its submenu at 0.4 opacity and makes
  // the other submenus follow the cursor; releasing over a submenu
  // item follows it (middle-button drag opens it in a new tab).
  (function initMenuDragDrop() {
    var menuLinks = $$("#main-menu > ul > li > a");
    if (!menuLinks.length) return;
    var submenus = [];
    var submenuLinks = [];
    menuLinks.forEach(function (a) {
      var s = a.parentElement.querySelector(":scope > ul.submenu");
      if (s) {
        submenus.push(s);
        submenuLinks = submenuLinks.concat($$("a", s));
      }
    });
    var which = null;
    var dragStartTarget = null;
    var dragStartSubmenu = null;
    var dragStarted = false;

    function menuLinksEnter(e) {
      var sub = e.currentTarget.parentElement.querySelector(":scope > ul.submenu");
      submenus.forEach(function (s) { s.style.display = "none"; });
      if (dragStartSubmenu) dragStartSubmenu.style.opacity = "";
      if (sub) sub.style.display = "block";
    }
    function startSubmenuEnter() {
      dragStartSubmenu.removeEventListener("mousemove", startSubmenuEnter);
      dragStartSubmenu.style.opacity = "";
    }
    function submenuLinkEnter(e) { e.currentTarget.classList.add("hover"); }
    function submenuLinksLeave(e) { e.currentTarget.classList.remove("hover"); }

    function doDragDrop() {
      dragStartTarget.removeEventListener("mouseleave", doDragDrop);
      submenus.forEach(function (s) { s.style.display = "none"; });
      if (dragStartSubmenu) {
        dragStartSubmenu.style.opacity = "0.4";
        dragStartSubmenu.style.display = "block";
        dragStartSubmenu.addEventListener("mousemove", startSubmenuEnter);
      }
      menuLinks.forEach(function (a) {
        a.addEventListener("mouseenter", menuLinksEnter);
      });
      submenuLinks.forEach(function (a) {
        a.addEventListener("mouseenter", submenuLinkEnter);
        a.addEventListener("mouseleave", submenuLinksLeave);
      });
      dragStarted = true;
    }
    function endDragDrop() {
      submenus.forEach(function (s) {
        s.style.opacity = "";
        s.style.display = "none";
      });
      if (dragStartSubmenu) dragStartSubmenu.removeEventListener("mousemove", startSubmenuEnter);
      menuLinks.forEach(function (a) {
        a.removeEventListener("mouseenter", menuLinksEnter);
      });
      submenuLinks.forEach(function (a) {
        a.removeEventListener("mouseenter", submenuLinkEnter);
        a.removeEventListener("mouseleave", submenuLinksLeave);
        a.classList.remove("hover");
      });
      dragStarted = false;
    }
    function onDocMouseup(e) {
      document.removeEventListener("mouseup", onDocMouseup);
      dragStartTarget.removeEventListener("mouseleave", doDragDrop);
      if (dragStarted) endDragDrop();
      var target = e.target;
      // Moebooru: only trigger click if it's a submenu link and the
      // button didn't change.
      var inside = submenus.some(function (s) { return s.contains(target); });
      if (inside && which === e.button) {
        if (which === 1) target.setAttribute("target", "_blank");
        target.click();
        target.removeAttribute("target");
      }
    }
    function onMouseDown(e) {
      which = e.button;
      if (which !== 0 && which !== 1) return;
      dragStartTarget = e.currentTarget;
      dragStartSubmenu = dragStartTarget.parentElement.querySelector(":scope > ul.submenu");
      document.addEventListener("mouseup", onDocMouseup);
      dragStartTarget.addEventListener("mouseleave", doDragDrop);
    }
    menuLinks.forEach(function (a) {
      a.addEventListener("mousedown", onMouseDown);
      // Moebooru: dragstart → false (no native link dragging).
      a.addEventListener("dragstart", function (e) { e.preventDefault(); });
    });
  })();

  // Moebooru init.cookie.js: the has_mail cookie (server-set on every
  // HTML response, UserCookieMiddleware) reveals the New Mail notice.
  if (getCookie("has_mail") === "1") {
    var mailNotice = document.getElementById("has-mail-notice");
    if (mailNotice) mailNotice.style.display = "inline";
  }

  // ------------------------------------------------------------------
  // Inline Login Popup (Moebooru layouts/_login.html.erb + user.js)
  // ------------------------------------------------------------------
  function initLoginPopup() {
    var bg = document.getElementById("login-background");
    var container = document.getElementById("login-container");
    var form = document.getElementById("login-popup");
    if (!bg || !container || !form) return;

    var tabLogin = document.getElementById("tab-login");
    var tabReset = document.getElementById("tab-reset");
    var loginText = document.getElementById("tab-login-text");
    var resetText = document.getElementById("tab-reset-text");
    var userInput = document.getElementById("login-popup-username");
    var emailRow = document.getElementById("login-popup-email-box");
    var emailInput = document.getElementById("login-popup-email");
    var passRow = document.getElementById("login-popup-password-box");
    var passInput = document.getElementById("login-popup-password");
    var confirmRow = document.getElementById("login-popup-password-confirm-box");
    var confirmInput = document.getElementById("login-popup-password-confirm");
    var submitBtn = document.getElementById("login-popup-submit");
    var cancelLink = document.getElementById("login-popup-cancel");
    var msgEl = document.getElementById("login-popup-message");

    var mode = "login";
    var userExists = null;
    var checkTimer = null;

    function setMsg(txt) {
      if (!msgEl) return;
      msgEl.textContent = txt || "";
      msgEl.style.display = txt ? "inline" : "none";
    }

    function setTab(nextMode) {
      mode = nextMode;
      var isReset = mode === "reset";
      if (tabLogin) tabLogin.classList.toggle("selected", !isReset);
      if (tabReset) tabReset.classList.toggle("selected", isReset);
      if (loginText) loginText.style.display = isReset ? "none" : "";
      if (resetText) resetText.style.display = isReset ? "" : "none";
      if (emailRow) emailRow.style.display = isReset ? "" : "none";
      if (passRow) passRow.style.display = isReset ? "none" : "";
      if (confirmRow) confirmRow.style.display = (!isReset && userExists === false) ? "" : "none";
      if (submitBtn) submitBtn.textContent = isReset ? "Reset Password" : (userExists === false ? "Register" : "Login");
      setMsg("");
    }

    function openPopup(initialMode) {
      userExists = null;
      setTab(initialMode || "login");
      bg.style.display = "";
      container.style.display = "";
      if (userInput) userInput.focus();
    }

    function closePopup() {
      bg.style.display = "none";
      container.style.display = "none";
      setMsg("");
    }

    function checkUsername() {
      var uname = (userInput && userInput.value || "").trim();
      if (uname.length < 2) {
        userExists = null;
        if (confirmRow) confirmRow.style.display = "none";
        if (submitBtn && mode === "login") submitBtn.textContent = "Login";
        setMsg("");
        return;
      }
      var params = new URLSearchParams();
      params.append("username", uname);
      fetch("/user/check.json", {
        method: "POST",
        credentials: "same-origin",
        headers: { "X-CSRFToken": getCookie("csrftoken") || "" },
        body: params
      }).then(function (r) { return r.ok ? r.json() : null; }).then(function (data) {
        if (!data || (userInput.value || "").trim() !== uname) return;
        userExists = !!data.exists;
        if (mode === "login") {
          if (userExists) {
            if (confirmRow) confirmRow.style.display = "none";
            if (submitBtn) submitBtn.textContent = "Login";
            setMsg("That username exists. Enter your password to log in.");
          } else {
            if (confirmRow) confirmRow.style.display = "";
            if (submitBtn) submitBtn.textContent = "Register";
            setMsg("That username does not exist yet. Confirm your password to create a new account.");
          }
        } else {
          if (!userExists) {
            setMsg("Unknown username.");
          } else if (data.no_email) {
            setMsg("That account has no email address set.");
          } else {
            setMsg("Enter the email address registered to this account.");
          }
        }
      }).catch(function () {});
    }

    if (userInput) {
      userInput.addEventListener("input", function () {
        clearTimeout(checkTimer);
        checkTimer = setTimeout(checkUsername, 350);
      });
    }
    if (tabLogin) {
      tabLogin.addEventListener("click", function (e) { e.preventDefault(); setTab("login"); });
    }
    if (tabReset) {
      tabReset.addEventListener("click", function (e) { e.preventDefault(); setTab("reset"); });
    }
    if (cancelLink) {
      cancelLink.addEventListener("click", function (e) { e.preventDefault(); closePopup(); });
    }
    container.addEventListener("click", function (e) {
      if (e.target === container || e.target.id === "login-container-inner") closePopup();
    });
    document.addEventListener("keydown", function (e) {
      if (e.key === "Escape" && container.style.display !== "none") closePopup();
    });

    form.addEventListener("submit", function (e) {
      e.preventDefault();
      var uname = (userInput.value || "").trim();
      if (!uname) { setMsg("Please enter a username."); return; }
      var csrf = getCookie("csrftoken") || "";

      if (mode === "reset") {
        var rParams = new URLSearchParams();
        rParams.append("user[name]", uname);
        rParams.append("user[email]", (emailInput.value || "").trim());
        setMsg("Sending reset request...");
        fetch("/user/reset_password/", {
          method: "POST",
          credentials: "same-origin",
          headers: { "X-CSRFToken": csrf },
          body: rParams
        }).then(function (r) {
          if (r.redirected) { location.href = r.url; return; }
          setMsg("If the username and email match, a password reset email has been sent.");
        }).catch(function () { setMsg("Reset request failed."); });
        return;
      }

      var pwd = passInput.value || "";
      if (!pwd) { setMsg("Please enter a password."); return; }

      if (userExists === false) {
        var pwd2 = confirmInput.value || "";
        if (pwd.length < 5) { setMsg("Password must be at least 5 characters."); return; }
        if (pwd !== pwd2) { setMsg("Passwords do not match."); return; }
        var sParams = new URLSearchParams();
        sParams.append("user[name]", uname);
        sParams.append("user[password]", pwd);
        sParams.append("user[password_confirmation]", pwd2);
        sParams.append("user[email]", "");
        setMsg("Creating account...");
        fetch("/register/", {
          method: "POST",
          credentials: "same-origin",
          headers: { "X-CSRFToken": csrf },
          body: sParams
        }).then(function (r) {
          if (r.redirected) { location.href = r.url; return; }
          return r.text().then(function () {
            setMsg("Could not create account (username may be taken, invalid, or an email address is required on /register/).");
          });
        }).catch(function () { setMsg("Signup failed."); });
        return;
      }

      var params = new URLSearchParams();
      params.append("username", uname);
      params.append("password", pwd);
      setMsg("Logging in...");
      fetch("/user/check.json", {
        method: "POST",
        credentials: "same-origin",
        headers: { "X-CSRFToken": csrf },
        body: params
      }).then(function (r) { return r.json(); }).then(function (data) {
        if (data && data.response === "success") {
          location.reload();
        } else if (data && data.response === "unknown-user") {
          userExists = false;
          if (confirmRow) confirmRow.style.display = "";
          if (submitBtn) submitBtn.textContent = "Register";
          setMsg("That username does not exist yet. Confirm your password to create a new account.");
        } else {
          setMsg((data && data.message) || "Invalid password.");
        }
      }).catch(function () { setMsg("Login failed."); });
    });

    // Open popup when clicking Login in top menu or any data-level="member" link while logged out
    var loginLink = document.getElementById("login-link");
    if (loginLink) {
      loginLink.addEventListener("click", function (e) {
        if (e.ctrlKey || e.metaKey || e.shiftKey || e.button !== 0) return;
        e.preventDefault();
        openPopup("login");
      });
    }
    document.addEventListener("click", function (e) {
      if (document.body.getAttribute("data-current-user")) return;
      var gated = e.target && e.target.closest ? e.target.closest('[data-level="member"]') : null;
      if (!gated) return;
      e.preventDefault();
      e.stopImmediatePropagation();
      openPopup("login");
    }, true);
    window.openLoginPopup = openPopup;
  }

  // ------------------------------------------------------------------
  // Sidebar Tag Hover Highlighting (Moebooru include_tag_hover_highlight)
  // ------------------------------------------------------------------
  function initTagHoverHighlight() {
    var sidebar = document.getElementById("tag-sidebar");
    var grid = document.getElementById("post-list-posts") || document.getElementById("similar-results");
    if (!sidebar || !grid) return;

    var gridItems = $$("li[data-post-id]", grid);
    var activeHighlighted = [];

    function clearHighlight() {
      for (var i = 0; i < activeHighlighted.length; i++) {
        activeHighlighted[i].classList.remove("tag-hover-highlight");
      }
      activeHighlighted.length = 0;
    }
    function tagForLink(a) {
      if (a._hoverTag !== undefined) return a._hoverTag;
      var tag = "";
      try {
        tag = new URL(a.href, location.origin).searchParams.get("tags") || "";
      } catch (err) { tag = ""; }
      tag = tag.replace(/^-/, "").trim();
      a._hoverTag = tag;
      return tag;
    }
    function tagSetForItem(li) {
      var raw = li.getAttribute("data-tags");
      if (raw == null) {
        var img = li.querySelector("img.preview");
        raw = (img ? img.getAttribute("alt") : "") || "";
      }
      if (li._hoverTagsRaw === raw && li._hoverTagSet) return li._hoverTagSet;
      var set = new Set();
      var parts = raw.split(/\s+/);
      for (var i = 0; i < parts.length; i++) {
        if (parts[i]) set.add(parts[i]);
      }
      li._hoverTagsRaw = raw;
      li._hoverTagSet = set;
      return set;
    }
    sidebar.addEventListener("mouseover", function (e) {
      var a = e.target && e.target.closest ? e.target.closest('a[href^="/?tags="]') : null;
      if (!a || a.classList.contains("no-browser-link")) return;
      var tag = tagForLink(a);
      if (!tag) return;
      clearHighlight();
      for (var i = 0; i < gridItems.length; i++) {
        var li = gridItems[i];
        if (tagSetForItem(li).has(tag)) {
          li.classList.add("tag-hover-highlight");
          activeHighlighted.push(li);
        }
      }
    });
    sidebar.addEventListener("mouseout", function (e) {
      if (!e.relatedTarget || !sidebar.contains(e.relatedTarget)) clearHighlight();
    });
  }

  // ------------------------------------------------------------------
  // Post Hover Overlay (Moebooru post/_hover.html.erb — Shift-hover)
  // ------------------------------------------------------------------
  function initPostHoverOverlay() {
    var overlay = document.getElementById("index-hover-overlay");
    var dataEl = document.getElementById("posts-hover-data");
    if (!overlay || !dataEl) return;
    var raw = {};
    try { raw = JSON.parse(dataEl.textContent); } catch (e) { return; }
    // Supports compact { tag_types: {...}, posts: {...} } shape as well as
    // flat { pid: {...} } dicts; window.__postsHoverMeta stays keyed by pid.
    var globalTagTypes = (raw && raw.posts && typeof raw.posts === "object")
      ? (raw.tag_types || {}) : null;
    var postsMeta = globalTagTypes !== null ? raw.posts : raw;
    window.__postsHoverMeta = postsMeta;

    var grid = document.getElementById("post-list-posts") || document.getElementById("similar-results");
    if (!grid) return;

    var elId = document.getElementById("hover-post-id");
    var elDims = document.getElementById("hover-dimensions");
    var elSize = document.getElementById("hover-file-size");
    var elRating = document.getElementById("hover-rating");
    var elScore = document.getElementById("hover-score");
    var elParent = document.getElementById("hover-is-parent");
    var elChild = document.getElementById("hover-is-child");
    var elPending = document.getElementById("hover-is-pending");
    var elFlagged = document.getElementById("hover-is-flagged");
    var elFlagBy = document.getElementById("hover-flagged-by");
    var elFlagReason = document.getElementById("hover-flagged-reason");
    var elTagsWrap = document.getElementById("hover-tags");

    var hoveredLi = null;
    var shiftDown = false;
    var RATING_LABELS = { s: "Safe", q: "Questionable", e: "Explicit" };

    function humanSize(bytes) {
      bytes = Number(bytes) || 0;
      if (bytes >= 1048576) return (bytes / 1048576).toFixed(1) + " MB";
      if (bytes >= 1024) return Math.round(bytes / 1024) + " KB";
      return bytes + " B";
    }

    function showHoverFor(li) {
      if (!li) return;
      var pid = li.getAttribute("data-post-id") || (li.id || "").replace(/^p/, "");
      var m = postsMeta[String(pid)];
      if (!m) return;
      elId.textContent = String(m.id);
      elDims.textContent = (m.width || 0) + "x" + (m.height || 0);
      elSize.textContent = humanSize(m.file_size);
      elRating.textContent = RATING_LABELS[m.rating] || m.rating || "";
      elScore.textContent = String(m.score || 0);
      elParent.style.display = m.has_children ? "" : "none";
      elChild.style.display = m.parent_id ? "" : "none";
      elPending.style.display = m.status === "pending" ? "" : "none";
      if (m.status === "flagged") {
        elFlagged.style.display = "";
        elFlagBy.textContent = m.flag_by || "system";
        elFlagReason.textContent = m.flag_reason || "";
      } else {
        elFlagged.style.display = "none";
      }
      var types = m.tag_types || globalTagTypes || {};
      var frag = document.createDocumentFragment();
      var parts = (m.tags || "").split(/\s+/);
      for (var i = 0; i < parts.length; i++) {
        var t = parts[i];
        if (!t) continue;
        var sp = document.createElement("span");
        sp.className = "tag-type-" + (types[t] || "general");
        sp.textContent = t;
        frag.appendChild(sp);
        frag.appendChild(document.createTextNode(" "));
      }
      elTagsWrap.textContent = "";
      elTagsWrap.appendChild(frag);
      var rect = li.getBoundingClientRect();
      overlay.style.display = "block";
      var left = Math.min(rect.left + window.scrollX, window.scrollX + window.innerWidth - overlay.offsetWidth - 12);
      var top = rect.bottom + window.scrollY + 2;
      overlay.style.left = Math.max(4, left) + "px";
      overlay.style.top = top + "px";
    }

    function hideHover() { overlay.style.display = "none"; }

    grid.addEventListener("mouseover", function (e) {
      var li = e.target && e.target.closest ? e.target.closest("li") : null;
      if (li && li.parentElement !== grid) li = null;
      if (li !== hoveredLi) {
        hoveredLi = li;
        if (shiftDown && hoveredLi) showHoverFor(hoveredLi);
        else hideHover();
      }
    });
    grid.addEventListener("mouseleave", function () {
      hoveredLi = null;
      hideHover();
    });
    document.addEventListener("keydown", function (e) {
      if (e.key === "Shift") {
        shiftDown = true;
        if (hoveredLi) showHoverFor(hoveredLi);
      }
    });
    document.addEventListener("keyup", function (e) {
      if (e.key === "Shift") {
        shiftDown = false;
        hideHover();
      }
    });
  }

  // ------------------------------------------------------------------
  // PostModeMenu + TagScript + Floating QuickEdit (Moebooru port)
  // ------------------------------------------------------------------
  function initPostModeMenu() {
    var modeSelect = document.getElementById("mode");
    var postListRoot = document.getElementById("post-list");
    if (!modeSelect || !postListRoot) return;

    var scriptBox = document.getElementById("edit-tag-script");
    var scriptInput = document.getElementById("tag-script");
    var applyAllLink = document.getElementById("apply-tag-script-all");
    var quickEdit = document.getElementById("quick-edit");
    var quickForm = document.getElementById("quick-edit-form");
    var quickId = document.getElementById("quick-edit-post-id");
    var quickTags = document.getElementById("quick-edit-tags");
    var quickCancel = quickEdit ? quickEdit.querySelector(".cancel") : null;
    var reparentChildId = null;

    if (scriptInput) {
      try { scriptInput.value = localStorage.getItem("youjo_tag_script") || ""; } catch (e) {}
      scriptInput.addEventListener("input", function () {
        try { localStorage.setItem("youjo_tag_script", scriptInput.value); } catch (e) {}
      });
    }

    function onModeChange() {
      var m = modeSelect.value;
      if (scriptBox) scriptBox.style.display = (m === "apply-tag-script") ? "" : "none";
      if (quickEdit && m !== "edit") quickEdit.style.display = "none";
      reparentChildId = null;
      $$("li.mode-selected", postListRoot).forEach(function (li) { li.classList.remove("mode-selected"); });
    }
    modeSelect.addEventListener("change", onModeChange);
    modeSelect.addEventListener("keyup", onModeChange);

    $$(".js-similar-mode").forEach(function (a) {
      a.addEventListener("click", function (e) {
        e.preventDefault();
        modeSelect.value = a.getAttribute("data-mode") || "view";
        onModeChange();
        blNotice("Mode set to: " + modeSelect.options[modeSelect.selectedIndex].textContent);
      });
    });

    function postBatchUpdate(entries, onDone) {
      var body = new URLSearchParams();
      Object.keys(entries).forEach(function (pid) {
        var fields = entries[pid];
        Object.keys(fields).forEach(function (k) {
          body.append("post[" + pid + "][" + k + "]", fields[k]);
        });
      });
      fetch("/post/update_batch.json", {
        method: "POST",
        credentials: "same-origin",
        headers: {
          "X-CSRFToken": getCookie("csrftoken") || "",
          "Accept": "application/json",
          "X-Requested-With": "XMLHttpRequest"
        },
        body: body
      }).then(function (r) {
        if (!r.ok) throw new Error("HTTP " + r.status);
        return r.json();
      }).then(function (data) {
        if (data && data.posts && window.__postsHoverMeta) {
          data.posts.forEach(function (p) {
            if (window.__postsHoverMeta[String(p.id)]) {
              window.__postsHoverMeta[String(p.id)].tags = p.tags;
              window.__postsHoverMeta[String(p.id)].parent_id = p.parent_id;
              window.__postsHoverMeta[String(p.id)].has_children = p.has_children;
            }
            var li = document.getElementById("p" + p.id);
            if (li) {
              li.setAttribute("data-tags", p.tags + " rating:" + p.rating + " status:" + p.status);
              li.classList.toggle("has-parent", !!p.parent_id);
              li.classList.toggle("has-children", !!p.has_children);
            }
          });
        }
        if (onDone) onDone(data);
      }).catch(function (err) {
        blNotice("Update failed: " + err.message);
      });
    }

    function applyTagScriptToTags(currentTagsStr, scriptStr) {
      var current = (currentTagsStr || "").trim().split(/\s+/).filter(Boolean);
      var tokens = (scriptStr || "").trim().split(/\s+/).filter(Boolean);
      var out = current.slice();
      var extraFields = {};
      var condPassed = true;
      for (var i = 0; i < tokens.length; i++) {
        var tok = tokens[i];
        if (tok.charAt(0) === "[" && tok.charAt(tok.length - 1) === "]") {
          var cond = tok.slice(1, -1).replace(/^if:/i, "");
          if (cond.charAt(0) === "-") condPassed = out.indexOf(cond.slice(1)) === -1;
          else condPassed = out.indexOf(cond) !== -1;
          continue;
        }
        if (!condPassed) continue;
        if (/^rating:([sqe])/i.test(tok)) {
          extraFields.rating = tok.split(":")[1].toLowerCase().charAt(0);
        } else if (/^parent:(\d*)$/i.test(tok)) {
          extraFields.parent_id = tok.split(":")[1];
        } else if (/^source:/i.test(tok)) {
          extraFields.source = tok.slice(7);
        } else if (/^-pool:/i.test(tok)) {
          if (out.indexOf(tok) === -1) out.push(tok);
        } else if (tok.charAt(0) === "-") {
          var rem = tok.slice(1);
          out = out.filter(function (t) { return t !== rem; });
        } else {
          if (out.indexOf(tok) === -1) out.push(tok);
        }
      }
      extraFields.tags = out.join(" ");
      return extraFields;
    }

    if (quickCancel && quickEdit) {
      quickCancel.addEventListener("click", function () { quickEdit.style.display = "none"; });
    }
    if (quickForm) {
      quickForm.addEventListener("submit", function (e) {
        e.preventDefault();
        var pid = quickId ? quickId.value : "";
        if (!pid) return;
        var entries = {};
        entries[pid] = { tags: quickTags.value };
        postBatchUpdate(entries, function () {
          quickEdit.style.display = "none";
          blNotice("Post #" + pid + " updated.");
        });
      });
    }
    document.addEventListener("keydown", function (e) {
      if (e.key === "Escape" && quickEdit && quickEdit.style.display !== "none") {
        quickEdit.style.display = "none";
      }
    });

    if (applyAllLink) {
      applyAllLink.addEventListener("click", function (e) {
        e.preventDefault();
        var script = (scriptInput && scriptInput.value || "").trim();
        if (!script) { blNotice("Enter a tag script first."); return; }
        var entries = {};
        var appliedLis = [];
        $$("ul#post-list-posts > li:not(.javascript-hide), ul#similar-results > li:not(.javascript-hide)", postListRoot).forEach(function (li) {
          var pid = li.getAttribute("data-post-id");
          var meta = window.__postsHoverMeta && window.__postsHoverMeta[String(pid)];
          if (!pid) return;
          entries[pid] = applyTagScriptToTags(meta ? meta.tags : "", script);
          appliedLis.push(li);
        });
        if (!appliedLis.length) return;
        postBatchUpdate(entries, function () {
          appliedLis.forEach(function (li) {
            var dl = li.querySelector("a.directlink");
            if (dl) dl.classList.add("tag-script-applied");
          });
          blNotice("Applied tag script to " + appliedLis.length + " posts.");
        });
      });
    }

    postListRoot.addEventListener("click", function (e) {
      var mode = modeSelect.value;
      if (mode === "view") return;
      var thumb = e.target && e.target.closest ? e.target.closest("a.thumb") : null;
      if (!thumb) return;
      var li = thumb.closest("li");
      var pid = li && li.getAttribute("data-post-id");
      if (!pid) return;
      e.preventDefault();
      var meta = window.__postsHoverMeta && window.__postsHoverMeta[String(pid)];

      if (mode === "edit" && quickEdit && quickId && quickTags) {
        quickId.value = pid;
        quickTags.value = meta ? (meta.tags + " ") : "";
        quickEdit.style.display = "";
        quickTags.focus();
      } else if (mode === "approve") {
        fetch("/post/" + pid + "/approve/", {
          method: "POST",
          credentials: "same-origin",
          headers: {
            "X-CSRFToken": getCookie("csrftoken") || "",
            "Accept": "application/json",
            "X-Requested-With": "XMLHttpRequest"
          }
        }).then(function (r) {
          if (!r.ok) throw new Error("HTTP " + r.status);
          li.classList.remove("pending", "flagged");
          blNotice("Post #" + pid + " approved.");
        }).catch(function () { blNotice("Could not approve post #" + pid + "."); });
      } else if (mode === "flag") {
        var reason = window.prompt("Enter a reason for flagging post #" + pid + ":");
        if (!reason) return;
        var fd = new URLSearchParams();
        fd.append("reason", reason);
        fetch("/post/" + pid + "/flag/", {
          method: "POST",
          credentials: "same-origin",
          headers: {
            "X-CSRFToken": getCookie("csrftoken") || "",
            "Accept": "application/json",
            "X-Requested-With": "XMLHttpRequest"
          },
          body: fd
        }).then(function (r) {
          if (!r.ok) throw new Error("HTTP " + r.status);
          li.classList.add("flagged");
          blNotice("Post #" + pid + " flagged.");
        }).catch(function () { blNotice("Could not flag post #" + pid + "."); });
      } else if (mode === "apply-tag-script") {
        var script = (scriptInput && scriptInput.value || "").trim();
        if (!script) { blNotice("Enter a tag script first."); return; }
        var entries = {};
        entries[pid] = applyTagScriptToTags(meta ? meta.tags : "", script);
        postBatchUpdate(entries, function () {
          var dl = li.querySelector("a.directlink");
          if (dl) dl.classList.add("tag-script-applied");
          blNotice("Applied tag script to post #" + pid + ".");
        });
      } else if (mode === "reparent-quick") {
        if (!reparentChildId) {
          reparentChildId = pid;
          li.classList.add("mode-selected");
          blNotice("Selected child #" + pid + ". Now click its parent post.");
        } else {
          var childId = reparentChildId;
          reparentChildId = null;
          $$("li.mode-selected", postListRoot).forEach(function (el) { el.classList.remove("mode-selected"); });
          if (childId === pid) return;
          var rep = {};
          rep[childId] = { parent_id: pid };
          postBatchUpdate(rep, function () {
            blNotice("Set post #" + pid + " as parent of #" + childId + ".");
          });
        }
      } else if (mode === "reparent") {
        var srcId = postListRoot.getAttribute("data-similar-source-id");
        if (!srcId || srcId === pid) return;
        var repSim = {};
        repSim[srcId] = { parent_id: pid };
        postBatchUpdate(repSim, function () {
          blNotice("Set post #" + pid + " as parent of #" + srcId + ".");
        });
      } else if (mode === "dupe") {
        var srcFlagId = postListRoot.getAttribute("data-similar-source-id");
        if (!srcFlagId || srcFlagId === pid) return;
        var fdupe = new URLSearchParams();
        fdupe.append("reason", "duplicate of post #" + pid);
        fetch("/post/" + srcFlagId + "/flag/", {
          method: "POST",
          credentials: "same-origin",
          headers: {
            "X-CSRFToken": getCookie("csrftoken") || "",
            "Accept": "application/json",
            "X-Requested-With": "XMLHttpRequest"
          },
          body: fdupe
        }).then(function (r) {
          if (!r.ok) throw new Error("HTTP " + r.status);
          blNotice("Flagged post #" + srcFlagId + " as duplicate of #" + pid + ".");
        }).catch(function () { blNotice("Could not flag duplicate."); });
      } else if (mode === "remove-from-pool") {
        var poolId = postListRoot.getAttribute("data-searching-pool-id");
        if (!poolId) return;
        fetch("/pool/" + poolId + "/remove_post/" + pid + "/", {
          method: "POST",
          credentials: "same-origin",
          headers: {
            "X-CSRFToken": getCookie("csrftoken") || "",
            "X-Requested-With": "XMLHttpRequest"
          }
        }).then(function (r) {
          if (!r.ok) throw new Error("HTTP " + r.status);
          li.classList.add("deleted");
          blNotice("Removed post #" + pid + " from pool.");
        }).catch(function () { blNotice("Could not remove post from pool."); });
      }
    });
  }

  // ------------------------------------------------------------------
  // Generic data-autocomplete widget (usernames & tag names)
  // ------------------------------------------------------------------
  function initAutocompleteInputs() {
    $$("input[data-autocomplete]").forEach(function (input) {
      var url = input.getAttribute("data-autocomplete");
      if (!url) return;
      var ul = document.createElement("ul");
      ul.className = "ac-dropdown";
      ul.style.display = "none";
      document.body.appendChild(ul);
      var items = [];
      var idx = -1;
      var timer = null;

      function hide() { ul.style.display = "none"; items = []; idx = -1; }
      function position() {
        var r = input.getBoundingClientRect();
        ul.style.left = (r.left + window.scrollX) + "px";
        ul.style.top = (r.bottom + window.scrollY) + "px";
        ul.style.minWidth = Math.max(160, r.width) + "px";
      }
      function pick(val) {
        input.value = val;
        hide();
        input.dispatchEvent(new Event("change", { bubbles: true }));
      }
      function render(list) {
        items = list || [];
        idx = -1;
        ul.innerHTML = "";
        if (!items.length) { hide(); return; }
        items.forEach(function (name, i) {
          var li = document.createElement("li");
          li.textContent = name;
          li.addEventListener("mousedown", function (e) { e.preventDefault(); pick(name); });
          ul.appendChild(li);
        });
        position();
        ul.style.display = "block";
      }
      input.addEventListener("input", function () {
        clearTimeout(timer);
        var q = (input.value || "").trim();
        if (q.length < 2) { hide(); return; }
        timer = setTimeout(function () {
          fetch(url + "?term=" + encodeURIComponent(q), { credentials: "same-origin" })
            .then(function (r) { return r.ok ? r.json() : []; })
            .then(function (data) { if ((input.value || "").trim() === q) render(data); })
            .catch(hide);
        }, 180);
      });
      input.addEventListener("keydown", function (e) {
        if (ul.style.display === "none") return;
        if (e.key === "ArrowDown") {
          e.preventDefault();
          idx = (idx + 1) % items.length;
        } else if (e.key === "ArrowUp") {
          e.preventDefault();
          idx = (idx - 1 + items.length) % items.length;
        } else if (e.key === "Enter" && idx >= 0) {
          e.preventDefault();
          pick(items[idx]);
          return;
        } else if (e.key === "Escape") {
          hide();
          return;
        } else {
          return;
        }
        $$("li", ul).forEach(function (li, i) { li.classList.toggle("focused", i === idx); });
      });
      input.addEventListener("blur", function () { setTimeout(hide, 120); });
    });
  }

  // ------------------------------------------------------------------
  // Inline Pool Select on Post Show (Moebooru pool/select)
  // ------------------------------------------------------------------
  function initInlinePoolSelect() {
    $$(".js-pool-select").forEach(function (link) {
      link.addEventListener("click", function (e) {
        var pid = link.getAttribute("data-post-id");
        if (!pid) return;
        e.preventDefault();
        var li = link.closest("li");
        if (!li) return;
        var existing = document.getElementById("pool-select-inline");
        if (existing) { existing.remove(); return; }
        fetch("/pool/select/?post_id=" + encodeURIComponent(pid), {
          credentials: "same-origin",
          headers: { "X-Requested-With": "XMLHttpRequest" }
        }).then(function (r) {
          if (!r.ok) throw new Error("fallback");
          return r.text();
        }).then(function (html) {
          var box = document.createElement("div");
          box.id = "pool-select-inline";
          box.innerHTML = html;
          li.appendChild(box);
          var form = box.querySelector("form");
          if (form) {
            form.addEventListener("submit", function (ev) {
              ev.preventDefault();
              var poolSel = form.querySelector('select[name="pool_id"], input[name="pool_id"]');
              if (poolSel && !(poolSel.value || "").trim()) {
                blNotice("Please select a pool.");
                return;
              }
              var fd = new URLSearchParams(new FormData(form));
              fetch(form.getAttribute("action"), {
                method: "POST",
                credentials: "same-origin",
                headers: {
                  "X-CSRFToken": getCookie("csrftoken") || "",
                  "X-Requested-With": "XMLHttpRequest",
                  "Accept": "application/json"
                },
                body: fd
              }).then(function (resp) {
                return resp.json().catch(function () { return null; }).then(function (data) {
                  if (!resp.ok || !data || !data.success) {
                    throw new Error((data && data.reason) || ("HTTP " + resp.status));
                  }
                  box.remove();
                  blNotice("Post added to pool.");
                  location.reload();
                });
              }).catch(function (err) {
                blNotice((err && err.message) || "Could not add post to pool.");
              });
            });
          }
        }).catch(function () {
          location.href = link.getAttribute("href");
        });
      });
    });
  }

  // ------------------------------------------------------------------
  // Comment index thumbnails blacklist replacement (Moebooru
  // Post.init_blacklisted({replace: true}) on /comment/)
  // ------------------------------------------------------------------
  function initCommentThumbBlacklists() {
    var list = document.getElementById("comment-list");
    if (!list) return;
    var src = document.getElementById("user-blacklisted-tags");
    var entries = [];
    try { entries = src ? JSON.parse(src.textContent) : []; } catch (e) {}
    var rules = entries.map(function (line) {
      var s = String(line).replace(/(rating:[qes])\w+/, "$1");
      var toks = s.match(/\S+/g) || [];
      var req = [], exc = [];
      toks.forEach(function (t) {
        if (t.charAt(0) === "-") exc.push(t.slice(1));
        else req.push(t);
      });
      return { req: req, exc: exc };
    }).filter(function (r) { return r.req.length > 0 || r.exc.length > 0; });

    $$("img.preview.javascript-hide", list).forEach(function (img) {
      var matchTags = (img.getAttribute("data-tags") || "").split(/\s+/).filter(Boolean);
      var hasTag = function (t) { return matchTags.indexOf(t) !== -1; };
      var isHidden = rules.some(function (r) {
        return r.req.every(hasTag) && !r.exc.some(hasTag);
      });
      if (!isHidden) {
        img.classList.remove("javascript-hide");
      } else {
        var link = img.closest("a");
        var ph = document.createElement("a");
        ph.href = "#";
        ph.className = "blacklist-placeholder";
        ph.textContent = "Hidden (click to show)";
        ph.addEventListener("click", function (e) {
          e.preventDefault();
          img.classList.remove("javascript-hide");
          ph.remove();
        });
        if (link && link.parentNode) link.parentNode.insertBefore(ph, link.nextSibling);
      }
    });
  }

  // ------------------------------------------------------------------
  // Pool import delete-mode & select/clear controls
  // ------------------------------------------------------------------
  function initPoolImportPage() {
    var root = document.getElementById("pool-import");
    if (!root) return;
    var delBox = document.getElementById("delete-mode");
    var selAll = document.getElementById("pool-import-select-all");
    var clrAll = document.getElementById("pool-import-clear-all");
    if (selAll) {
      selAll.addEventListener("click", function () {
        $$('input[name^="posts["]', root).forEach(function (cb) { cb.checked = true; });
      });
    }
    if (clrAll) {
      clrAll.addEventListener("click", function () {
        $$('input[name^="posts["]', root).forEach(function (cb) { cb.checked = false; });
      });
    }
    root.addEventListener("click", function (e) {
      if (!delBox || !delBox.checked) return;
      var li = e.target && e.target.closest ? e.target.closest("#post-list-posts > li") : null;
      if (!li) return;
      e.preventDefault();
      li.remove();
    });
  }

  // ------------------------------------------------------------------
  // Moebooru Post.InitBrowserLinks() — rewrite thumbnail links to
  // /post/browse/#<id>[/<tags>|/pool:<id>] when User#use_browser is on.
  // ------------------------------------------------------------------
  function initBrowserLinks() {
    // Authoritatively trust the server-rendered data-use-browser attribute
    // when present so a stale user_info cookie can never force /post/browse/.
    var bodyAttr = document.body ? document.body.getAttribute("data-use-browser") : null;
    var enabled = false;
    if (bodyAttr !== null) {
      enabled = bodyAttr === "1";
    } else {
      var cookieInfo = getCookie("user_info");
      if (cookieInfo) {
        var parts = cookieInfo.split(";");
        if (parts.length >= 3 && parts[2] === "1") enabled = true;
      }
    }
    if (!enabled) return;

    var poolMatch = location.pathname.match(/^\/pool\/(\d+)\/?$/);
    var currentPoolId = poolMatch ? poolMatch[1] : null;
    var searchTags = "";
    try {
      var sp = new URLSearchParams(location.search);
      searchTags = (sp.get("tags") || "").trim();
    } catch (_) {}

    $$("ul#post-list-posts a.thumb, ul.post-list-posts a.thumb").forEach(function (a) {
      if (a.classList.contains("no-browser-link") || a.closest(".no-browser-link")) return;
      var href = a.getAttribute("href") || "";
      if (href.indexOf("#") !== -1) return;
      var m = href.match(/^\/post\/(\d+)\/?(?:\?.*)?$/);
      if (!m) return;
      var target = "/post/browse/#" + m[1];
      if (currentPoolId) {
        target += "/pool:" + currentPoolId;
      } else if (searchTags) {
        target += "/" + encodeURIComponent(searchTags);
      }
      a.setAttribute("data-orig-href", href);
      a.setAttribute("href", target);
    });
  }

  // ------------------------------------------------------------------
  // Moebooru PreloadPosts — prefetch next page thumbnails on idle
  // ------------------------------------------------------------------
  function initPreloadPosts() {
    var el = document.getElementById("preload-posts-data");
    if (!el) return;
    var items;
    try {
      items = JSON.parse(el.textContent || "[]");
    } catch (_) {
      return;
    }
    if (!Array.isArray(items) || !items.length) return;
    function run() {
      items.slice(0, 40).forEach(function (item) {
        if (item && item.url) {
          var img = new Image();
          img.decoding = "async";
          img.src = item.url;
        }
      });
    }
    if (document.readyState === "complete") {
      if (typeof requestIdleCallback === "function") requestIdleCallback(run, { timeout: 2000 });
      else setTimeout(run, 300);
    } else {
      window.addEventListener("load", function () {
        if (typeof requestIdleCallback === "function") requestIdleCallback(run, { timeout: 2000 });
        else setTimeout(run, 300);
      });
    }
  }

  initCommentThumbBlacklists();
  initPoolImportPage();
  initLoginPopup();
  initTagHoverHighlight();
  initPostHoverOverlay();
  initPostModeMenu();
  initAutocompleteInputs();
  initInlinePoolSelect();
  initAvatarCrop();
  initDmail();
  initBrowserLinks();
  initPreloadPosts();
})();
