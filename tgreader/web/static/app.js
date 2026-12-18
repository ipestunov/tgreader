/* tgreader UI — vanilla JS, no framework, no CDN.
 *
 * Two layers:
 *   - shared handlers (mark read, star, folder/tag chips, suggestions) work on
 *     every page and are unchanged from the 2-column era
 *   - the 3-column shell: nav swaps the page in place (columns 2 and 3 plus the
 *     nav state), a feed row loads the post body into the reader column, and
 *     media polls /media until the worker delivers the bytes
 *
 * Because columns are swapped, every handler is delegated from `document`.
 * A listener bound to an element at boot dies with that element on the first
 * swap -- which is how search and "Load more" used to work exactly once.
 *
 * Everything degrades: without JS the feed rows still link to /read/{id} and
 * the app works as a plain reader.
 *
 * Post text is untrusted input (it comes from arbitrary Telegram channels), so
 * it is always written with textContent or escaped — never raw innerHTML.
 */
(function () {
  "use strict";

  var SHELL = document.querySelector(".shell");
  var FEED_COL = document.getElementById("feed-col");
  var READER_COL = document.getElementById("reader-col");

  /* ----------------------------------------------------------- utilities */
  async function post(url, body) {
    var res = await fetch(url, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body || {}),
    });
    var data = await res.json().catch(function () { return {}; });
    if (!res.ok) throw new Error(data.detail || res.statusText);
    return data;
  }

  function get(url) {
    return fetch(url).then(function (res) {
      if (!res.ok) throw new Error(res.statusText);
      return res.text();
    });
  }

  /* Only the global "Unread" pill. Folder rows carry their own counts, and a
     `.nav-item .pill` selector stamped the global total onto every folder. */
  function setUnreadCount(n) {
    document.querySelectorAll("[data-unread-total]").forEach(function (el) {
      el.textContent = n;
    });
  }

  /* Every sidebar pill -- total, per folder, per channel -- from one request.
     Called after anything that changes read state. Opening a post used to
     update none of them, so the counts were stale until the next nav click. */
  function refreshUnread() {
    return fetch("/api/unread").then(function (res) {
      if (!res.ok) throw new Error(res.statusText);
      return res.json();
    }).then(function (u) {
      setUnreadCount(u.total);
      [["data-unread-channel", u.channels], ["data-unread-folder", u.folders]].forEach(function (pair) {
        document.querySelectorAll("[" + pair[0] + "]").forEach(function (el) {
          var n = pair[1][el.getAttribute(pair[0])] || 0;
          el.textContent = n;
          el.hidden = !n;
        });
      });
      /* The feed's All / Unread switch. Tag scopes are not in /api/unread and
         carry no data-unread-scope, so they refresh on the next navigation. */
      document.querySelectorAll("[data-unread-scope]").forEach(function (el) {
        var s = el.dataset.unreadScope, i = s.indexOf(":");
        var n = s === "total" ? u.total
              : (s.slice(0, i) === "channel" ? u.channels : u.folders)[s.slice(i + 1)];
        if (n !== undefined) el.textContent = n;
      });
      setStarredCount(u.starred);
    }).catch(function (e) { console.error(e); });
  }

  /* The sidebar's Starred pill and the unscoped feed's Starred count. */
  function setStarredCount(n) {
    if (n === undefined) return;
    document.querySelectorAll("[data-starred-total]").forEach(function (el) {
      el.textContent = n;
      if (el.classList.contains("pill")) el.hidden = !n;
    });
  }

  /* ========================================================= local times ==== */
  /* Timestamps are stored and rendered in UTC (the server cannot know the
     browser's zone); every `time[data-local]` is rewritten here into local
     time, with the full local date and zone in its tooltip. A MutationObserver
     covers everything inserted later -- nav swaps, the reader column, Load
     more -- so no code path has to remember to call this. */
  function pad(n) { return n < 10 ? "0" + n : String(n); }
  function zoneName(d) {
    try {
      var part = new Intl.DateTimeFormat(undefined, { timeZoneName: "short" })
        .formatToParts(d).filter(function (p) { return p.type === "timeZoneName"; })[0];
      return part ? part.value : "";
    } catch (e) { return ""; }
  }
  function localizeTimes(root) {
    var list = root.matches && root.matches("time[data-local]") ? [root] : [];
    if (root.querySelectorAll) list = list.concat(Array.prototype.slice.call(
      root.querySelectorAll("time[data-local]")));
    list.forEach(function (el) {
      var iso = el.getAttribute("datetime") || "";
      /* No offset would make Date() read it as local time; the data is UTC. */
      if (iso && !/(Z|[+-]\d\d:?\d\d)$/.test(iso)) iso += "Z";
      var d = new Date(iso);
      if (isNaN(d)) return;
      var day = d.getFullYear() + "-" + pad(d.getMonth() + 1) + "-" + pad(d.getDate());
      var kind = el.dataset.local;
      var text = kind === "date" ? day : day + " " + pad(d.getHours()) + ":" + pad(d.getMinutes());
      if (kind === "datetime-tz") text += " " + zoneName(d);
      if (el.textContent !== text) el.textContent = text;
      el.title = d.toLocaleString(undefined, { dateStyle: "full", timeStyle: "long" });
    });
  }
  localizeTimes(document);
  new MutationObserver(function (records) {
    records.forEach(function (r) {
      r.addedNodes.forEach(function (n) { if (n.nodeType === 1) localizeTimes(n); });
    });
  }).observe(document.body, { childList: true, subtree: true });

  /* ============================================ sidebar: expandable folders ==== */
  /* Folders render open, so every channel is visible by default now that a
     channel in a folder is listed ONLY inside it. The folders you close are a
     per-browser convenience, kept in localStorage; it can throw (private mode,
     blocked storage), hence the guards. */
  var CLOSED_KEY = "tgreader.closedFolders";
  function closedFolders() {
    try { return JSON.parse(localStorage.getItem(CLOSED_KEY) || "[]"); } catch (e) { return []; }
  }
  function saveClosedFolders(list) {
    try { localStorage.setItem(CLOSED_KEY, JSON.stringify(list)); } catch (e) { /* ignore */ }
  }
  function setFolderOpen(folder, open) {
    var caret = folder.querySelector(".nav-caret");
    var sub = folder.querySelector(".nav-sub");
    if (!caret || !sub || caret.disabled) return;
    caret.setAttribute("aria-expanded", String(open));
    caret.title = open ? "Hide channels" : "Show channels";
    sub.hidden = !open;
  }
  /* Applied to a freshly fetched nav BEFORE it is swapped in, so closed
     folders do not flash open. A folder holding the channel being read stays
     open even if closed, or the highlighted channel would be invisible. */
  function applyFolderState(root) {
    var closed = closedFolders();
    root.querySelectorAll(".nav-folder").forEach(function (folder) {
      setFolderOpen(folder, closed.indexOf(folder.dataset.folderSlug) === -1 ||
                            !!folder.querySelector(".nav-sub-item.is-active"));
    });
  }
  document.addEventListener("click", function (ev) {
    var caret = ev.target.closest(".nav-caret");
    if (!caret) return;
    ev.preventDefault();
    var folder = caret.closest(".nav-folder");
    var open = caret.getAttribute("aria-expanded") !== "true";
    setFolderOpen(folder, open);
    var list = closedFolders().filter(function (s) { return s !== folder.dataset.folderSlug; });
    if (!open) list.push(folder.dataset.folderSlug);
    saveClosedFolders(list);
  });
  applyFolderState(document);

  /* A post can have both an in-reader control and a Telegram link, or
     appear in multiple stories. Keep all its digest links in sync. */
  function setDigestPostRead(id, read) {
    if (!FEED_COL) return false;
    var changed = false;
    FEED_COL.querySelectorAll('[data-digest-post="' + id + '"]').forEach(function (link) {
      if (link.classList.contains("is-unread") === read) changed = true;
      link.classList.toggle("is-read", read);
      link.classList.toggle("is-unread", !read);
      link.title = read ? "Read" : "Unread";
    });
    return changed;
  }

  /* ================================================== shared: mark read ==== */
  document.addEventListener("click", async function (ev) {
    var btn = ev.target.closest(".btn-read");
    if (!btn) return;
    ev.preventDefault();
    var id = btn.dataset.postId;
    var currentlyRead = btn.dataset.read === "true";
    var row = btn.closest(".row, .card");
    try {
      var out = await post("/api/read", { post_id: id, read: !currentlyRead });
      btn.dataset.read = String(!currentlyRead);
      btn.textContent = !currentlyRead ? "Mark unread" : "Mark read";
      if (row) {
        row.classList.toggle("is-unread", currentlyRead);
        var dot = row.querySelector(".dot");
        if (dot) dot.title = currentlyRead ? "read" : "unread";
      }
      setDigestPostRead(id, !currentlyRead);
      refreshUnread();
    } catch (e) { console.error(e); }
  });

  /* ================================================ shared: mark all read ==== */
  document.addEventListener("click", async function (ev) {
    var btn = ev.target.closest("[data-read-all]");
    if (!btn) return;
    ev.preventDefault();
    var channel = btn.dataset.readAll || "";
    if (!confirm(channel ? "Mark every post in @" + channel + " as read?"
                          : "Mark ALL posts as read?")) return;
    try {
      var out = await post("/api/read-all", { channel: channel || null });
      refreshUnread();
      document.querySelectorAll(".row.is-unread, .card.is-unread").forEach(function (r) {
        r.classList.remove("is-unread");
      });
      var label = "Marked " + out.marked;
      btn.textContent = label;
      setTimeout(function () { btn.textContent = "Mark all read"; }, 1600);
    } catch (e) { console.error(e); }
  });

  /* ============================================== shared: star a post ==== */
  /* A star is per post (Starred tab, kept by the retention prune); a channel
     is favorited instead (below). They used to be one channel-level "star". */
  async function toggleStar(btn) {
    var id = btn.dataset.starPost;
    var on = btn.dataset.on !== "true";
    try { await setStar(id, on); } catch (e) { console.error(e); }
  }
  /* Shared by the reader button and the feed-row swipe: both views of the
     post (button, row ★) follow the new state. */
  async function setStar(id, on) {
    var out = await post("/api/star", { post_id: Number(id), starred: on });
    setStarredCount(out.count);
    document.querySelectorAll('[data-star-post="' + id + '"]').forEach(function (btn) {
      btn.dataset.on = String(on);
      btn.classList.toggle("is-on", on);
      btn.textContent = on ? "★ Starred" : "☆ Star";
    });
    /* The post's feed row shows a ★ while it is starred. */
    document.querySelectorAll('.row[data-post-id="' + id + '"]').forEach(function (row) {
      var mark = row.querySelector(".row-star");
      if (on && !mark) {
        mark = document.createElement("span");
        mark.className = "star row-star";
        mark.title = "Starred post";
        mark.textContent = "★";
        row.querySelector(".row-time").before(mark);
      } else if (!on && mark) { mark.remove(); }
    });
  }
  document.addEventListener("click", function (ev) {
    var btn = ev.target.closest("[data-star-post]");
    if (!btn) return;
    ev.preventDefault();
    toggleStar(btn);
  });
  /* `s` stars the post open in the reader, in the 3-column shell and on /read. */
  document.addEventListener("keydown", function (ev) {
    if (ev.key !== "s" || ev.metaKey || ev.ctrlKey || ev.altKey) return;
    if (ev.target.matches && ev.target.matches("input, textarea, select, [contenteditable]")) return;
    var btn = document.querySelector(".reader [data-star-post]");
    if (!btn) return;
    ev.preventDefault();
    toggleStar(btn);
  });

  /* ======================================== shared: favorite a channel ==== */
  document.addEventListener("click", async function (ev) {
    var btn = ev.target.closest("[data-favorite]");
    if (!btn) return;
    ev.preventDefault();
    var handle = btn.dataset.favorite;
    var on = btn.dataset.on !== "true";
    try {
      await post("/api/favorite", { handle: handle, favorite: on });
      btn.dataset.on = String(on);
      btn.classList.toggle("is-on", on);
      btn.classList.toggle("btn-primary", on && !btn.dataset.label);
      btn.textContent = (on ? "♥" : "♡") + (btn.dataset.label ? " Favorite" : "");
      document.querySelectorAll('a[href="/?channel=' + handle + '"]').forEach(function (a) {
        var title = a.querySelector(".chan-title");
        if (!title) return;
        var mark = title.querySelector(".fav");
        if (on && !mark) {
          mark = document.createElement("span");
          mark.className = "fav";
          mark.title = "Favorite channel";
          mark.textContent = "♥";
          title.insertBefore(mark, title.firstChild);
        } else if (!on && mark) { mark.remove(); }
      });
    } catch (e) { console.error(e); }
  });

  /* ================================================= shared: folder chips ==== */
  document.addEventListener("click", async function (ev) {
    var chip = ev.target.closest("button.chip[data-folder]");
    if (!chip) return;
    ev.preventDefault();
    var holder = document.querySelector("[data-handle]");
    if (!holder) return;
    var on = chip.classList.toggle("is-on");
    var active = Array.prototype.map.call(
      document.querySelectorAll("button.chip[data-folder].is-on"),
      function (c) { return c.dataset.folder; });
    try {
      await post("/api/folders", { handle: holder.dataset.handle, folders: active });
    } catch (e) {
      chip.classList.toggle("is-on", !on);   /* revert on failure */
      console.error(e);
    }
  });

  /* ====================================================== shared: tag chips ==== */
  document.addEventListener("click", async function (ev) {
    var chip = ev.target.closest("button.chip[data-tag]");
    if (!chip) return;
    ev.preventDefault();
    var holder = document.querySelector("[data-handle]");
    if (!holder) return;
    var on = chip.classList.toggle("is-on");
    try {
      await post("/api/tags", {
        handle: holder.dataset.handle, tag: chip.dataset.tag, remove: !on });
    } catch (e) {
      chip.classList.toggle("is-on", !on);
      console.error(e);
    }
  });

  document.addEventListener("submit", async function (ev) {
    var form = ev.target.closest("form[data-newtag]");
    if (!form) return;
    ev.preventDefault();
    var holder = document.querySelector("[data-handle]");
    var input = form.querySelector('input[name="tag"]');
    var value = (input.value || "").trim();
    if (!holder || !value) return;
    try {
      await post("/api/tags", { handle: holder.dataset.handle, tag: value });
      reloadPage();
    } catch (e) { console.error(e); }
  });

  /* ======================================= shared: create / delete taxonomy ==== */
  /* `data-create="folder|tag"` forms on Settings and the channel page. On a
     channel page the form carries `data-handle`, so a new folder is created
     with that channel already in it. */
  document.addEventListener("submit", async function (ev) {
    var form = ev.target.closest("form[data-create]");
    if (!form) return;
    ev.preventDefault();
    var data = Object.fromEntries(new FormData(form));
    if (!(data.name || "").trim()) return;
    if (form.dataset.handle) data.handle = form.dataset.handle;
    try {
      await post("/api/" + form.dataset.create + "s/create", data);
      reloadPage();
    } catch (e) {
      alert(e.message);
    }
  });

  document.addEventListener("click", async function (ev) {
    var btn = ev.target.closest("[data-delete]");
    if (!btn) return;
    ev.preventDefault();
    var kind = btn.dataset.delete;
    if (!confirm("Delete " + kind + " “" + btn.dataset.name + "”? Channels are not affected.")) return;
    try {
      await post("/api/" + kind + "s/delete", { slug: btn.dataset.slug });
      reloadPage();
    } catch (e) {
      alert(e.message);
    }
  });

  /* ======================================================= rename a folder ==== */
  /* The row and its form swap places; the slug (and so every link and the
     sidebar's remembered state) is unchanged by a rename. */
  function setRenaming(row, on) {
    row.querySelector(".folder-view").hidden = on;
    row.querySelector(".row-actions").hidden = on;
    var form = row.querySelector(".folder-rename");
    form.hidden = !on;
    if (on) {
      var input = form.querySelector('input[name="name"]');
      input.focus();
      input.select();
    } else {
      form.reset();                       /* back to the saved name and icon */
    }
  }
  document.addEventListener("click", function (ev) {
    var open = ev.target.closest("[data-rename-open]");
    var cancel = ev.target.closest("[data-rename-cancel]");
    if (!open && !cancel) return;
    ev.preventDefault();
    setRenaming((open || cancel).closest("[data-folder-row]"), !!open);
  });
  document.addEventListener("keydown", function (ev) {
    if (ev.key !== "Escape") return;
    var form = ev.target.closest && ev.target.closest(".folder-rename");
    if (form) setRenaming(form.closest("[data-folder-row]"), false);
  });
  document.addEventListener("submit", async function (ev) {
    var form = ev.target.closest("form[data-rename-folder]");
    if (!form) return;
    ev.preventDefault();
    var data = Object.fromEntries(new FormData(form));
    if (!(data.name || "").trim()) return;
    data.slug = form.dataset.renameFolder;
    var save = form.querySelector('button[type="submit"]');
    save.disabled = true;
    try {
      await post("/api/folders/rename", data);
      reloadPage();                       /* also refreshes the sidebar's folder name */
    } catch (e) {
      save.disabled = false;
      alert(e.message);
    }
  });

  /* ===================================================== remove a channel ==== */
  document.addEventListener("click", async function (ev) {
    var btn = ev.target.closest("[data-remove-channel]");
    if (!btn) return;
    ev.preventDefault();
    if (!confirm("Remove “" + btn.dataset.title + "”?\n\nIts cached posts, media and " +
                 "picture are deleted. This cannot be undone.")) return;
    btn.disabled = true;
    try {
      var out = await post("/api/channels/remove", { handle: btn.dataset.removeChannel });
      navigate("/manage?removed=" + encodeURIComponent(out.handle) +
               "&posts=" + out.posts + "&freed=" + encodeURIComponent(out.freed));
    } catch (e) {
      btn.disabled = false;
      alert(e.message);
    }
  });

  /* ============================================ shared: suggest classification ==== */
  document.addEventListener("click", async function (ev) {
    var suggestBtn = ev.target.closest("#suggest-btn");
    if (!suggestBtn) return;
    var status = document.getElementById("suggest-status");
    suggestBtn.disabled = true;
    status.hidden = false;
    status.textContent = "Asking the model about recent posts… (usually 15–30 s)";
    try {
      var out = await post("/api/suggest", { handle: suggestBtn.dataset.handle });
      status.textContent = out.count
        ? out.count + " suggestion(s) — review below."
        : "No suggestions — the channel needs at least a few cached posts. " +
          "Backfill more history and try again.";
      if (out.count) setTimeout(reloadPage, 900);
      else suggestBtn.disabled = false;
    } catch (e) {
      status.textContent = "Failed: " + e.message;
      suggestBtn.disabled = false;
    }
  });

  document.addEventListener("click", async function (ev) {
    var applyBtn = ev.target.closest("[data-apply]");
    var dismissBtn = ev.target.closest("[data-dismiss]");
    if (!applyBtn && !dismissBtn) return;
    ev.preventDefault();
    var btn = applyBtn || dismissBtn;
    var id = applyBtn ? applyBtn.dataset.apply : dismissBtn.dataset.dismiss;
    var item = btn.closest(".suggest-item");
    try {
      await post("/api/suggest/resolve", { id: Number(id), apply: Boolean(applyBtn) });
      if (item) {
        item.style.opacity = "0.45";
        var label = applyBtn ? "Applied" : "Dismissed";
        var span = document.createElement("span");
        span.className = "hint";
        span.textContent = label;
        item.appendChild(span);
        item.querySelectorAll("button").forEach(function (b) { b.disabled = true; });
      }
      if (applyBtn) setTimeout(reloadPage, 450);
    } catch (e) { console.error(e); }
  });

  /* ============================================ 3-col: in-place navigation ==== */
  /*
   * A nav click fetches the target page and swaps the shell in place: the
   * shell's layout class, column 2, column 3 and the nav state.
   *
   * This used to swap only .feed-head/.feed-list/.feed-more inside column 2.
   * Settings, Health and Diagnostics have no .feed-list, so clicking them
   * changed nothing (or only the header) until a reload, and their layout
   * could never switch from three columns to the full-width system layout.
   */
  document.addEventListener("click", function (ev) {
    var link = ev.target.closest("a[data-nav]");
    /* The reader's "Feed" button is a data-nav link too, but it is handled in
       place (it only closes the reader); without this check the delegated
       handler also navigated to its href and dropped the channel scope. */
    if (!link || ev.defaultPrevented || ev.metaKey || ev.ctrlKey || ev.shiftKey || ev.altKey || ev.button !== 0) return;
    ev.preventDefault();
    navigate(link.getAttribute("href"));
  });

  document.addEventListener("submit", function (ev) {
    var form = ev.target.closest("[data-nav-form]");
    if (!form) return;
    ev.preventDefault();
    var params = new URLSearchParams(new FormData(form));
    navigate("/?" + params.toString());
  });

  /* ===================================================== phone: nav drawer ====
   * Below 900px the navigation column is an off-canvas drawer. State lives on
   * <body> (`nav-open`), outside the swapped columns, so in-place navigation
   * never resets it by accident; it is closed explicitly on every nav click.
   */
  var MENU_BTN = document.querySelector(".topbar-menu");
  function isPhone() { return window.matchMedia("(max-width: 900px)").matches; }
  function drawerOpen() { return document.body.classList.contains("nav-open"); }
  /* Opening the drawer (and a post, below) adds a history entry for the same
     URL, so the phone's swipe-back closes it instead of leaving the site.
     Closing it by hand goes back through that entry rather than stacking a
     second one; picking a destination lets navigate() replace it. */
  function openDrawer() {
    if (drawerOpen()) return;
    setDrawer(true);
    history.pushState({ url: currentUrl(), drawer: true }, "", currentUrl());
  }
  function closeDrawer() {
    if (!drawerOpen()) return;
    if (history.state && history.state.drawer) history.back();   /* popstate closes it */
    else setDrawer(false);
  }
  function setDrawer(open) {
    document.body.classList.toggle("nav-open", open);
    if (MENU_BTN) {
      MENU_BTN.setAttribute("aria-expanded", open ? "true" : "false");
      MENU_BTN.setAttribute("aria-label", open ? "Close menu" : "Open menu");
    }
  }
  document.addEventListener("click", function (ev) {
    if (ev.target.closest(".topbar-menu")) { if (drawerOpen()) closeDrawer(); else openDrawer(); return; }
    if (ev.target.closest("[data-nav-close]")) { closeDrawer(); return; }
    /* Picking a destination (or a folder name) closes the drawer; the caret
       only expands, so the drawer stays open for it. */
    if (ev.target.closest("#nav a[data-nav]")) setDrawer(false);
  });
  document.addEventListener("keydown", function (ev) {
    if (ev.key === "Escape") closeDrawer();
  });
  /* Rotating or resizing to desktop width must not leave the page scroll-locked. */
  window.addEventListener("resize", function () {
    if (window.innerWidth > 900) setDrawer(false);
  });
  /* Top bar shows what the feed is currently showing, and flags unread. */
  function syncTopbar() {
    var t = document.getElementById("topbar-title");
    var h = document.querySelector("#feed-col .feed-head h1");
    if (t) t.textContent = (h && h.textContent.replace(/\s+/g, " ").trim()) || "reader";
    var badge = document.querySelector("[data-unread-total-badge]");
    var total = document.querySelector("[data-unread-total]");
    if (badge && total) badge.hidden = !(parseInt(total.textContent, 10) > 0);
  }
  syncTopbar();

  function currentUrl() { return location.pathname + location.search; }

  function reloadPage() { navigate(currentUrl(), { push: false }); }

  /* URL whose page is actually in the columns. Drawer and post entries share
     their page's URL, so popstate compares against this to tell "close the
     overlay" from "load a different page". */
  var renderedUrl = currentUrl();

  function navigate(url, opts) {
    var push = !opts || opts.push !== false;
    if (!SHELL || !FEED_COL || !READER_COL) { window.location.href = url; return Promise.resolve(); }
    return get(url).then(function (html) {
      var doc = new DOMParser().parseFromString(html, "text/html");
      var nextShell = doc.querySelector(".shell");
      var nextFeed = doc.getElementById("feed-col");
      var nextReader = doc.getElementById("reader-col");
      if (!nextShell || !nextFeed || !nextReader) throw new Error("not a shell page");

      /* Leaving through the drawer or from an open post on a phone replaces
         that entry: back from the new page should land on the old page,
         not on a menu or post that is no longer on screen. */
      var overlay = history.state && (history.state.drawer || history.state.post);
      if (push && overlay) history.replaceState({ url: url }, "", url);
      else if (push && url !== currentUrl()) history.pushState({ url: url }, "", url);
      renderedUrl = url.split("#")[0];
      document.title = doc.title;

      /* Switching scope inside the feed keeps the post you are reading; any
         other move (to or from a system screen, a channel card) takes the
         target page's reader column as rendered. */
      var keepReader = !SHELL.classList.contains("is-system") &&
        !nextShell.classList.contains("is-system") &&
        nextFeed.querySelector(".feed-list") && READER_COL.querySelector(".reader");

      SHELL.className = nextShell.className;
      adopt(FEED_COL, nextFeed);
      FEED_COL.scrollTop = 0;
      if (!keepReader) {
        adopt(READER_COL, nextReader);
        READER_COL.scrollTop = 0;
      }
      swapNav(doc);
      syncTopbar();
      hydrateMedia(document);
      if (!keepReader) autoloadReader();
      scrollToHash(url);
      scheduleLiveRefresh();
    }).catch(function (err) {
      console.error("in-place navigation failed, reloading:", err);
      window.location.href = url;      /* fall back to a real navigation */
    });
  }

  /* A page marked `data-live-refresh="ms"` (the Add page while a channel is
     queued or backfilling) re-fetches itself until nothing is in progress.
     Bound to the URL it was set for, so navigating away cancels it. */
  var liveRefreshTimer = null;
  function scheduleLiveRefresh() {
    clearTimeout(liveRefreshTimer);
    var el = document.querySelector("[data-live-refresh]");
    if (!el) return;
    var url = currentUrl();
    liveRefreshTimer = setTimeout(function () {
      if (currentUrl() === url) navigate(url, { push: false });
    }, Number(el.dataset.liveRefresh) || 4000);
  }

  /* In-place navigation skips the browser's own jump to `#anchor`. */
  function scrollToHash(url) {
    var hash = url.split("#")[1];
    var el = hash && document.getElementById(decodeURIComponent(hash));
    if (el) el.scrollIntoView({ block: "start" });
  }

  function adopt(target, source) {
    target.replaceChildren.apply(target, Array.prototype.map.call(
      Array.prototype.slice.call(source.childNodes),
      function (n) { return document.adoptNode(n); }));
  }

  /* The server marks the active nav item and counts unread; take both from the
     fetched page instead of guessing from the URL. Scroll position is kept so
     a long channel list does not jump back to the top on every click. */
  function swapNav(doc) {
    applyFolderState(doc);
    [".nav-scroll", ".nav-foot"].forEach(function (sel) {
      var cur = document.querySelector("#nav " + sel);
      var next = doc.querySelector("#nav " + sel);
      if (!cur || !next) return;
      var top = cur.scrollTop;
      adopt(cur, next);
      cur.scrollTop = top;
    });
  }

  window.addEventListener("popstate", function (ev) {
    var st = ev.state || {};
    setDrawer(false);
    if (currentUrl() === renderedUrl) {
      if (st.post) openPost(st.post, feedRow(st.post), { push: false });
      else closeReader();
      return;
    }
    navigate(currentUrl(), { push: false }).then(function () {
      if (st.post) openPost(st.post, feedRow(st.post), { push: false });
    });
  });

  /* ================================================== 3-col: open a post ==== */
  if (FEED_COL) {
    FEED_COL.addEventListener("click", function (ev) {
      var row = ev.target.closest("[data-open]");
      if (row && !ev.target.closest("a")) openPost(row.dataset.open, row);
    });
    FEED_COL.addEventListener("keydown", function (ev) {
      if (ev.key !== "Enter" && ev.key !== " ") return;
      var row = ev.target.closest("[data-open]");
      if (!row) return;
      ev.preventDefault();
      openPost(row.dataset.open, row);
    });
  }

  /* ================================================ phone: feed gestures ==== */
  /* The left edge opens the drawer; farther in, swipe the row to toggle read
   * or star. The right edge and both edges on overlays are left to browser
   * history, so a swipe back can still close the drawer or reader. */
  var SWIPE_EDGE = 28, SWIPE_LOCK = 10, SWIPE_FIRE = 80;
  var swipe = null;

  function canSwipeDrawer() {
    return MENU_BTN && SHELL && isPhone() && !drawerOpen() && !SHELL.classList.contains("reader-open");
  }

  function rowIsStarred(row) { return !!row.querySelector(".row-star"); }

  function swipeLabel(row, dx) {
    if (dx > 0) return row.classList.contains("is-unread") ? "✓ Read" : "● Unread";
    return rowIsStarred(row) ? "☆ Unstar" : "★ Star";
  }

  function endSwipe() {
    if (!swipe) return;
    var s = swipe;
    swipe = null;
    if (!s.under) return;
    s.row.style.transition = "transform .18s ease-out";
    s.row.style.transform = "";
    setTimeout(function () {
      s.row.classList.remove("is-swiping");
      s.row.style.transition = "";
      s.under.remove();
    }, 200);
  }

  async function fireSwipe(row, dx) {
    var id = row.dataset.postId;
    try {
      if (dx > 0) {
        var read = row.classList.contains("is-unread");
        await post("/api/read", { post_id: Number(id), read: read });
        row.classList.toggle("is-unread", !read);
        var dot = row.querySelector(".dot");
        if (dot) dot.title = read ? "read" : "unread";
        document.querySelectorAll('.btn-read[data-post-id="' + id + '"]').forEach(function (btn) {
          btn.dataset.read = String(read);
          btn.textContent = read ? "Mark unread" : "Mark read";
        });
        refreshUnread();
      } else {
        await setStar(id, !rowIsStarred(row));
      }
    } catch (e) { console.error(e); }
  }

  if (FEED_COL) {
    FEED_COL.addEventListener("touchstart", function (ev) {
      endSwipe();
      if (ev.touches.length !== 1) return;
      var t = ev.touches[0];
      var row = null;
      if (t.clientX < SWIPE_EDGE) {
        if (!canSwipeDrawer() || !ev.target.closest(".feed-list")) return;
        /* Mobile Safari reserves the outermost edge for Back before touchmove.
           Claim only that strip, and only while the feed can open the drawer. */
        if (t.clientX <= 20 && /iPhone|iPad|iPod|Mac/.test(navigator.platform)) ev.preventDefault();
      } else {
        if (t.clientX > window.innerWidth - SWIPE_EDGE) return;
        row = ev.target.closest(".row[data-post-id]");
        if (!row) return;
      }
      swipe = { row: row, x: t.clientX, y: t.clientY, dx: 0, mode: null, under: null };
    }, { passive: false });

    FEED_COL.addEventListener("touchmove", function (ev) {
      if (!swipe) return;
      if (ev.touches.length !== 1) { endSwipe(); return; }
      var t = ev.touches[0];
      var dx = t.clientX - swipe.x, dy = t.clientY - swipe.y;
      if (!swipe.mode) {
        if (Math.abs(dx) < SWIPE_LOCK && Math.abs(dy) < SWIPE_LOCK) return;
        /* A mostly vertical move is a scroll: give the gesture back. */
        if (Math.abs(dy) >= Math.abs(dx) || (!swipe.row && dx < 0)) { endSwipe(); return; }
        swipe.mode = "x";
      }
      ev.preventDefault();
      swipe.dx = dx;
      if (!swipe.row) return;
      if (!swipe.under) {
        var under = document.createElement("div");
        under.className = "swipe-under";
        under.setAttribute("aria-hidden", "true");
        under.style.top = swipe.row.offsetTop + "px";
        under.style.height = swipe.row.offsetHeight + "px";
        swipe.row.before(under);
        swipe.under = under;
        swipe.row.classList.add("is-swiping");
      }
      swipe.row.style.transform = "translateX(" + dx + "px)";
      var u = swipe.under;
      u.classList.toggle("is-read", dx > 0);
      u.classList.toggle("is-star", dx < 0);
      u.classList.toggle("is-armed", Math.abs(dx) >= SWIPE_FIRE);
      u.textContent = swipeLabel(swipe.row, dx);
    }, { passive: false });

    FEED_COL.addEventListener("touchend", function (ev) {
      if (!swipe) return;
      if (swipe.mode) {
        ev.preventDefault();          /* no click: a swipe must not open the post */
        if (swipe.row) {
          if (Math.abs(swipe.dx) >= SWIPE_FIRE) fireSwipe(swipe.row, swipe.dx);
        } else {
          var t = ev.changedTouches[0];
          var dx = t.clientX - swipe.x;
          if (dx >= SWIPE_FIRE && dx > Math.abs(t.clientY - swipe.y) && canSwipeDrawer()) openDrawer();
        }
      }
      endSwipe();
    }, { passive: false });
    FEED_COL.addEventListener("touchcancel", endSwipe);
  }

  function feedRow(id) {
    return FEED_COL && FEED_COL.querySelector('.row[data-open="' + id + '"]');
  }

  /* On a phone the window scrolls, and the reader replaces the feed, so the
     feed position is saved on open and restored on close. */
  var feedScrollY = 0;

  function openPost(id, row, opts) {
    var push = !opts || opts.push !== false;
    if (isPhone() && push) {
      /* Post-to-post inside the reader replaces the entry: one swipe back
         always returns to the feed. */
      if (history.state && history.state.post) history.replaceState({ url: currentUrl(), post: id }, "", currentUrl());
      else history.pushState({ url: currentUrl(), post: id }, "", currentUrl());
    }
    if (isPhone() && SHELL && !SHELL.classList.contains("reader-open")) feedScrollY = window.scrollY;
    document.querySelectorAll(".row.is-open").forEach(function (el) {
      el.classList.remove("is-open");
    });
    if (row) row.classList.add("is-open");
    if (SHELL) SHELL.classList.add("reader-open");
    if (isPhone()) window.scrollTo(0, 0);
    if (!READER_COL) { window.location.href = "/read/" + id + "?auto=1"; return; }

    get("/read/" + id + "/fragment").then(function (html) {
      READER_COL.innerHTML = html;
      READER_COL.scrollTop = 0;
      hydrateMedia(READER_COL);
      var digestChanged = setDigestPostRead(id, true);
      var wasUnread = row && row.classList.contains("is-unread");
      if (row) {
        row.classList.remove("is-unread");
        var dot = row.querySelector(".dot");
        if (dot) dot.title = "read";
      }
      if (wasUnread || digestChanged) refreshUnread();   /* the fragment route marked it read */
    }).catch(function () {
      window.location.href = "/read/" + id + "?auto=1";
    });
  }

  if (READER_COL) {
    READER_COL.addEventListener("click", function (ev) {
      var back = ev.target.closest(".reader-back");
      if (back) {
        ev.preventDefault();
        if (history.state && history.state.post) history.back();   /* popstate closes it */
        else closeReader();
        return;
      }
      var link = ev.target.closest("[data-open]");
      if (link) {
        ev.preventDefault();
        openPost(link.dataset.open, null);
      }
    });
  }

  function closeReader() {
    if (!SHELL || !SHELL.classList.contains("reader-open")) return;
    SHELL.classList.remove("reader-open");
    document.querySelectorAll(".row.is-open").forEach(function (el) {
      el.classList.remove("is-open");
    });
    if (isPhone()) window.scrollTo(0, feedScrollY);
  }

  /* ================================================== 3-col: media lazy-load ==== */
  /*
   * /media/{id}/{i} answers ONLY from the on-disk cache. On a miss it enqueues
   * a fetch for the worker and returns 404, because the web tier must never
   * hold a Telegram client: a session file is not safe for concurrent use, and
   * a second client on it raises AuthKeyDuplicated and invalidates the auth
   * key, which means re-logging in on a real account. So we poll until the
   * worker has the file, then point the element at it.
   *
   * Reliability notes, each from a real failure:
   *   - Polls use HEAD. GET pulled the whole file just to learn it existed,
   *     then the element downloaded it again.
   *   - Elements carry `data-src`, not `src`, until the file is cached, so the
   *     browser shows no broken-image icon and fires no competing request.
   *   - The budget is ~90s with backoff. The worker drains every 8s, one item
   *     at a time, and a queued video ahead of a photo can hold it up well past
   *     the old ~25s budget. On timeout the item offers a Retry instead of a
   *     dead end.
   *   - Videos are click-to-load (`data-on-click`): they can be hundreds of MB,
   *     all of it through the worker's session.
   */
  var POLL_DELAYS = [600, 1000, 1500, 2000, 3000, 4000, 5000, 6000, 8000, 8000,
                     10000, 10000, 12000, 12000];

  /* Rich Text posts mark where each photo or video belongs with an empty
     `figure.rich-media[data-rich-index]` in the text. The real media figures
     are rendered once, after the text (the lazy-load markup lives in one
     place); this moves each into its slot. A media list left empty is hidden. */
  function placeRichMedia(scope) {
    (scope || document).querySelectorAll(".reader").forEach(function (article) {
      var list = article.querySelector(".reader-media");
      if (!list) return;
      article.querySelectorAll("figure.rich-media[data-rich-index]").forEach(function (slot) {
        var item = list.querySelector('.media-item[data-index="' + slot.dataset.richIndex + '"]');
        if (item) slot.insertBefore(item, slot.firstChild);
      });
      if (!list.querySelector(".media-item, .link-preview, .unsupported")) list.hidden = true;
    });
  }

  function hydrateMedia(scope) {
    placeRichMedia(scope);
    (scope || document).querySelectorAll("[data-media]").forEach(function (item) {
      if (item.dataset.hydrated) return;
      item.dataset.hydrated = "1";
      if (item.hasAttribute("data-on-click")) return;   /* waits for a click */
      startMedia(item);
    });
  }

  function startMedia(item) {
    item.classList.remove("is-idle", "is-failed", "is-ready");
    item.classList.add("is-pending");
    setStatus(item, item.dataset.kind === "photo" ? "loading…" : "fetching from Telegram…");
    pollMedia(item, 0, item.dataset.kind !== "photo");
  }

  function setStatus(item, text, retry) {
    var status = item.querySelector(".media-status");
    if (!status) return;
    status.textContent = text;
    if (retry) {
      var btn = document.createElement("button");
      btn.type = "button";
      btn.className = "btn btn-sm media-retry";
      btn.textContent = "Retry";
      status.append(" ", btn);
    }
  }

  function mediaUrl(item) {
    return "/media/" + item.dataset.postId + "/" + item.dataset.index;
  }

  function pollMedia(item, attempt, autoplay) {
    if (!item.isConnected) return;     /* the reader moved on to another post */
    if (attempt >= POLL_DELAYS.length) {
      item.classList.remove("is-pending");
      item.classList.add("is-failed");
      setStatus(item, "not available yet —", true);
      return;
    }
    fetch(mediaUrl(item), { method: "HEAD", cache: "no-store" }).then(function (res) {
      if (!res.ok) throw new Error("miss");
      showMedia(item, autoplay);
    }).catch(function () {
      setTimeout(function () { pollMedia(item, attempt + 1, autoplay); }, POLL_DELAYS[attempt]);
    });
  }

  function showMedia(item, autoplay) {
    var el = item.querySelector("img, video, audio");
    if (!el) return;
    el.addEventListener("error", function () {
      item.classList.remove("is-pending", "is-ready");
      item.classList.add("is-failed");
      setStatus(item, "could not load —", true);
    }, { once: true });
    el.addEventListener(el.tagName === "IMG" ? "load" : "loadedmetadata", function () {
      item.classList.remove("is-pending");
      item.classList.add("is-ready");
      setStatus(item, "");
    }, { once: true });
    el.src = el.dataset.src || mediaUrl(item);
    el.hidden = false;
    var load = item.querySelector(".media-load");
    if (load) load.hidden = true;
    if (autoplay && el.tagName === "VIDEO") {
      el.play().catch(function () { /* autoplay refused; controls remain */ });
    }
  }

  document.addEventListener("click", function (ev) {
    var btn = ev.target.closest(".media-load, .media-retry");
    if (!btn) return;
    var item = btn.closest("[data-media]");
    if (!item) return;
    ev.preventDefault();
    if (btn.classList.contains("media-load")) btn.disabled = true;
    startMedia(item);
  });

  /* ==================================================== 3-col: load more ==== */
  document.addEventListener("click", async function (ev) {
    var loadMore = ev.target.closest("#load-more");
    if (!loadMore) return;
    var list = document.querySelector(".feed-list") || document.getElementById("feed");
    if (!list) return;
    var params = new URLSearchParams();
    params.set("limit", "60");
    params.set("offset", String(list.querySelectorAll(".row, .card").length));
    if (loadMore.dataset.folder) params.set("folder", loadMore.dataset.folder);
    if (loadMore.dataset.tag) params.set("tag", loadMore.dataset.tag);
    if (loadMore.dataset.channel) params.set("channel", loadMore.dataset.channel);
    if (loadMore.dataset.unread === "1") params.set("unread", "1");
    if (loadMore.dataset.starred === "1") params.set("starred", "1");
    loadMore.textContent = "Loading…";
    try {
      var out = await (await fetch("/api/posts?" + params.toString())).json();
      if (!out.posts.length) {
        loadMore.textContent = "No more posts";
        loadMore.disabled = true;
        return;
      }
      out.posts.forEach(function (p) { list.appendChild(buildRow(p)); });
      loadMore.textContent = "Load more";
    } catch (e) {
      loadMore.textContent = "Retry";
      console.error(e);
    }
  });

  function buildRow(p) {
    var el = document.createElement("article");
    el.className = "row" + (p.is_read ? "" : " is-unread");
    el.dataset.postId = p.id;
    el.dataset.open = p.id;
    el.tabIndex = 0;
    el.setAttribute("role", "button");

    var head = document.createElement("div");
    head.className = "row-head";

    var dot = document.createElement("span");
    dot.className = "dot";
    var channel = document.createElement("span");
    channel.className = "row-channel";
    channel.textContent = p.title || p.handle;
    var time = document.createElement("time");
    time.className = "row-time";
    time.dateTime = p.date || "";
    time.dataset.local = "datetime";
    time.textContent = (p.date || "").slice(0, 16).replace("T", " ");   /* localized on insert */
    head.append(dot, channel);
    if (p.is_starred) {
      var star = document.createElement("span");
      star.className = "star row-star";
      star.title = "Starred post";
      star.textContent = "★";
      head.append(star);
    }
    head.append(time);

    var text = document.createElement("p");
    text.className = "row-text";
    text.textContent = p.text || "[media only — no caption]";

    el.append(head, text);
    return el;
  }

  /* ================================================ add channel form ==== */
  document.addEventListener("submit", async function (ev) {
    var addForm = ev.target.closest("#add-form");
    if (!addForm) return;
    ev.preventDefault();
    var input = document.getElementById("handle");
    var msg = document.getElementById("add-msg");
    msg.className = "add-msg";
    msg.textContent = "queueing…";
    try {
      var out = await post("/api/channels", { handle: input.value });
      msg.className = "add-msg is-ok";
      msg.textContent = out.message || "queued";
      input.value = "";
      setTimeout(reloadPage, 1200);
    } catch (e) {
      msg.className = "add-msg is-err";
      msg.textContent = e.message;
    }
  });

  /* ======================================= channel card: deep backfill ==== */
  document.addEventListener("submit", async function (ev) {
    var form = ev.target.closest("form[data-backfill]");
    if (!form) return;
    ev.preventDefault();
    var msg = document.getElementById("backfill-msg");
    msg.className = "add-msg";
    msg.textContent = "queueing…";
    try {
      var out = await post("/api/channels/backfill", {
        handle: form.dataset.backfill,
        days: Number(form.elements.days.value)
      });
      msg.className = "add-msg is-ok";
      msg.textContent = out.message || "queued";
      setTimeout(reloadPage, 1200);
    } catch (e) {
      msg.className = "add-msg is-err";
      msg.textContent = e.message;
    }
  });

  /* ============================================ read-mode keyboard nav ==== */
  var reader = document.getElementById("reader");
  if (reader) {
    document.addEventListener("keydown", function (ev) {
      if (ev.target.matches("input, textarea")) return;
      var key = ev.key;
      var link =
        key === "j" ? reader.querySelector('[data-key="j"]') :
        key === "k" ? reader.querySelector('[data-key="k"]') :
        key === "n" ? reader.querySelector('[data-key="n"]') :
        key === "N" ? reader.querySelector('[data-key="N"]') : null;
      if (link) { window.location.href = link.getAttribute("href"); return; }
      if (key === "Escape") window.location.href = "/";
      if (key === "u") {
        var btn = document.querySelector(".btn-read");
        if (btn) btn.click();
      }
    });
  }

  /* ------------------------------------------------------------- boot --- */
  hydrateMedia(document);

  /* Land on the newest post so the reader column is never empty on arrival. */
  function autoloadReader() {
    var autoload = READER_COL && READER_COL.querySelector("[data-autoload]");
    if (!autoload || !FEED_COL) return;
    /* On a phone the reader replaces the feed, so opening a post unasked would hide it. */
    if (isPhone()) return;
    var row = FEED_COL.querySelector('.row[data-open="' + autoload.dataset.autoload + '"]');
    openPost(autoload.dataset.autoload, row);
  }
  autoloadReader();
  scheduleLiveRefresh();

  /* ------------------------------------------------------ daily digest */
  /* Generate (or regenerate) the day's digest, then reload so the page shows
     the new row. The route races the scheduler's lock; the loser gets a
     plain message rather than a double generation. */
  document.addEventListener("click", async function (ev) {
    var btn = ev.target.closest("[data-digest-generate]");
    if (!btn) return;
    btn.disabled = true;
    btn.textContent = "Generating\u2026 can take a few minutes";
    try {
      await post("/api/digest/generate", { date: btn.dataset.date || null });
      window.location.reload();
    } catch (err) {
      alert(err.message);
      btn.disabled = false;
      btn.textContent = "Generate now";
    }
  });

  /* Reading the summary IS catching up: mark every included post read. */
  document.addEventListener("click", async function (ev) {
    var btn = ev.target.closest("[data-digest-read]");
    if (!btn) return;
    btn.disabled = true;
    try {
      await post("/api/digest/read", { date: btn.dataset.date || null });
      window.location.reload();
    } catch (err) {
      alert(err.message);
      btn.disabled = false;
    }
  });

  /* ---------------------------------------------------- digest settings */
  /* One form, saved as a whole; the server validates and answers 400 with
     the field that is wrong. Number fields go as text -- the server parses
     both the JSON body and the stored rows the same way. */
  function digestSettingsPayload(form) {
    var out = {};
    Array.prototype.forEach.call(form.elements, function (el) {
      if (!el.name) return;
      out[el.name] = el.type === "checkbox" ? el.checked : el.value;
    });
    return out;
  }

  document.addEventListener("submit", async function (ev) {
    var form = ev.target.closest("form[data-digest-settings]");
    if (!form) return;
    ev.preventDefault();
    var msg = document.getElementById("ds-msg");
    msg.className = "add-msg";
    msg.textContent = "saving…";
    try {
      await post("/api/digest/settings", digestSettingsPayload(form));
      msg.className = "add-msg is-ok";
      msg.textContent = "Saved. Applies from the next generation.";
      setTimeout(reloadPage, 900);
    } catch (e) {
      msg.className = "add-msg is-err";
      msg.textContent = e.message;
    }
  });

  document.addEventListener("click", async function (ev) {
    var btn = ev.target.closest("[data-digest-settings-reset]");
    if (!btn) return;
    if (!confirm("Drop the values set here and go back to the .env defaults?")) return;
    try {
      await post("/api/digest/settings/reset", {});
      reloadPage();
    } catch (e) {
      alert(e.message);
    }
  });

  /* Checks what is in the form, saved or not: try a model before committing
     the day's digest to it. */
  document.addEventListener("click", async function (ev) {
    var btn = ev.target.closest("[data-digest-check-model]");
    if (!btn) return;
    var form = btn.closest("form");
    var msg = document.getElementById("ds-check-msg");
    btn.disabled = true;
    msg.className = "add-msg";
    msg.textContent = "asking the model…";
    try {
      var out = await post("/api/digest/settings/check-model", digestSettingsPayload(form));
      msg.className = "add-msg " + (out.ok ? "is-ok" : "is-err");
      msg.textContent = out.message;
    } catch (e) {
      msg.className = "add-msg is-err";
      msg.textContent = e.message;
    } finally {
      btn.disabled = false;
    }
  });

  /* Model hints follow the provider. The catalog is JSON in the page, read at
     event time, because nav swaps replace the form without rerunning scripts. */
  document.addEventListener("change", function (ev) {
    if (ev.target.id !== "ds-provider") return;
    var catalogEl = document.getElementById("ds-model-catalog");
    var list = document.getElementById("ds-model-hints");
    if (!catalogEl || !list) return;
    var spec = JSON.parse(catalogEl.textContent)[ev.target.value] || { models: [] };
    list.textContent = "";
    spec.models.forEach(function (m) {
      var opt = document.createElement("option");
      opt.value = m;
      list.appendChild(opt);
    });
    var model = document.getElementById("ds-model");
    if (model && spec.models.length && spec.models.indexOf(model.value) === -1) {
      model.value = spec.models[0];
    } else if (model && !spec.models.length && ev.target.value === "openrouter") {
      model.value = "";
      model.focus();
    }
  });
})();
