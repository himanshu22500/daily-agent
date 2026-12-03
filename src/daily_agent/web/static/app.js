// Progressive enhancement for the insight feed. Without this file everything
// still works: cards link to /i/<key>, forms post and redirect, "Load more" is a
// link. JS adds the reader overlay, in-place actions, sharing, view tracking.
(() => {
  const feed = document.getElementById("feed");

  // A selected chip far along its row (a resume point in the Interview tab)
  // starts out of view; bring it in without moving the page.
  document.querySelectorAll(".chips").forEach((row) => {
    const activeChip = row.querySelector(".chip.on");
    if (activeChip && activeChip !== row.firstElementChild) {
      activeChip.scrollIntoView({ block: "nearest", inline: "center" });
    }
  });
  const sessionId = feed && feed.dataset.session;
  const overlay = document.getElementById("reader-overlay");
  const toastEl = document.getElementById("toast");

  // --- Seen = actually on screen ---------------------------------------------
  // A card counts once it is mostly visible (or fills half the screen) for
  // DWELL_MS; opening it in the reader counts immediately. Views are batched to
  // /seen; a beacon flushes the rest when the page is hidden or closed.
  const DWELL_MS = 1000;
  const pending = new Set();
  const counted = new Set();
  const timers = new Map();
  let flushTimer = null;

  function flush(beacon) {
    clearTimeout(flushTimer);
    if (!pending.size || !sessionId) return;
    const body = JSON.stringify({ session: sessionId, keys: [...pending] });
    pending.clear();
    if (beacon && navigator.sendBeacon && navigator.sendBeacon("/seen", body)) return;
    fetch("/seen", {
      method: "POST",
      body,
      keepalive: true,
      headers: { "Content-Type": "application/json", "X-Requested-With": "fetch" },
    }).catch(() => {});
  }

  function markSeen(key, { now = false } = {}) {
    if (!key || counted.has(key)) return;
    counted.add(key);
    pending.add(key);
    const card = feedCard(key);
    if (card) {
      card.classList.remove("is-new");
      const dot = card.querySelector(".dot");
      if (dot) dot.remove();
    }
    clearTimeout(flushTimer);
    if (now) flush(false);
    else flushTimer = setTimeout(() => flush(false), 1500);
  }

  function onScreen(entry) {
    if (!entry.isIntersecting) return false;
    const viewport = (entry.rootBounds && entry.rootBounds.height) || innerHeight;
    return entry.intersectionRatio >= 0.6 || entry.intersectionRect.height >= viewport / 2;
  }

  const seenObserver = new IntersectionObserver(
    (entries) => {
      for (const entry of entries) {
        const key = entry.target.dataset.key;
        if (!key || counted.has(key)) continue;
        if (onScreen(entry)) {
          if (!timers.has(key)) {
            timers.set(
              key,
              setTimeout(() => {
                timers.delete(key);
                seenObserver.unobserve(entry.target);
                markSeen(key);
              }, DWELL_MS),
            );
          }
        } else {
          clearTimeout(timers.get(key));
          timers.delete(key);
        }
      }
    },
    { threshold: [0, 0.25, 0.5, 0.6, 0.75, 1] },
  );

  document.addEventListener("visibilitychange", () => {
    if (document.hidden) flush(true);
  });
  addEventListener("pagehide", () => flush(true));

  function feedCard(key) {
    if (!key || !feed) return null;
    for (const card of feed.querySelectorAll("[data-card][data-key]")) {
      if (card.dataset.key === key) return card;
    }
    return null;
  }

  // --- Infinite scroll ----------------------------------------------------------
  const moreObserver = new IntersectionObserver(
    (entries) => {
      for (const entry of entries) if (entry.isIntersecting) loadMore(entry.target);
    },
    { rootMargin: "800px 0px" },
  );

  async function loadMore(link) {
    moreObserver.unobserve(link);
    link.textContent = "Loading…";
    try {
      const url = new URL(link.href);
      url.searchParams.set("partial", "1");
      const res = await fetch(url);
      if (!res.ok && res.status !== 410) throw new Error(String(res.status));
      link.outerHTML = await res.text(); // 410 = expired edition: shows a refresh note
      watch();
    } catch {
      link.textContent = "Load more";
    }
  }

  function watch() {
    document.querySelectorAll("a[data-more]").forEach((a) => moreObserver.observe(a));
    document.querySelectorAll("[data-card][data-key]").forEach((card) => {
      if (!counted.has(card.dataset.key)) seenObserver.observe(card);
    });
  }
  watch();

  // --- Toast, copy, share ------------------------------------------------------
  let toastTimer = null;
  function toast(message) {
    if (!toastEl) return;
    toastEl.textContent = message;
    toastEl.hidden = false;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => (toastEl.hidden = true), 1800);
  }

  function legacyCopy(text) {
    const area = document.createElement("textarea");
    area.value = text;
    area.setAttribute("readonly", "");
    area.style.position = "fixed";
    area.style.opacity = "0";
    document.body.appendChild(area);
    area.select();
    document.execCommand("copy");
    area.remove();
  }

  async function copy(text) {
    try {
      if (navigator.clipboard && window.isSecureContext) {
        await navigator.clipboard.writeText(text);
      } else {
        legacyCopy(text); // the Clipboard API needs HTTPS; plain-http tailnet URL
      }
    } catch {
      legacyCopy(text);
    }
    toast("Copied to clipboard");
  }

  async function share(button) {
    const title = button.dataset.title || "";
    const text = `${title}\n\n${button.dataset.text || ""}`.trim();
    if (navigator.share) {
      try {
        await navigator.share({ title, text });
        return;
      } catch (error) {
        if (error && error.name === "AbortError") return;
      }
    }
    copy(text); // no share sheet (needs HTTPS): copy instead
  }

  // --- Reader text size (the "Aa" button) -------------------------------------------
  // Stored on <html> as data-reader-size. It must not share the button's
  // data-textsize name, or every click would match closest("[data-textsize]").
  const SIZES = [
    ["", "Default"],
    ["lg", "Large"],
    ["xl", "Extra large"],
  ];
  const root = document.documentElement;
  root.dataset.readerSize = localStorage.getItem("readerTextSize") || "";
  function cycleTextSize() {
    const index = SIZES.findIndex(([value]) => value === (root.dataset.readerSize || ""));
    const [value, name] = SIZES[(index + 1) % SIZES.length];
    root.dataset.readerSize = value;
    localStorage.setItem("readerTextSize", value);
    toast(`Text size: ${name}`);
  }

  // --- Reader overlay: tap a card, read, ✕ or Back returns to the same spot ----------
  // Each article opened in the overlay is one history entry with a depth, so
  // Back steps to the previous article (Read next) while ✕ closes to the feed.
  let feedUrl = null;

  function readerDepth() {
    return history.state && history.state.reader ? history.state.depth || 1 : 0;
  }

  async function openReader(href, push = true) {
    const url = new URL(href, location.href);
    if (overlay.hidden) feedUrl = location.pathname + location.search;
    const fragment = new URL(url);
    fragment.searchParams.set("partial", "1");
    fragment.searchParams.set("from", feedUrl || "/");
    try {
      const res = await fetch(fragment);
      if (!res.ok) throw new Error(String(res.status));
      overlay.innerHTML = await res.text();
    } catch {
      location.href = href;
      return;
    }
    overlay.hidden = false;
    overlay.scrollTop = 0;
    root.classList.add("reading");
    if (push) {
      history.pushState({ reader: url.pathname, depth: readerDepth() + 1 }, "", url.pathname);
    }
    const reader = overlay.querySelector("[data-reader]");
    markSeen(reader && reader.dataset.key, { now: true });
    askReady();
    codeReady();
  }

  function hideReader() {
    if (!overlay || overlay.hidden) return;
    overlay.hidden = true;
    overlay.innerHTML = "";
    root.classList.remove("reading");
  }

  function closeReader() {
    const depth = readerDepth();
    if (depth) history.go(-depth);
    else hideReader();
  }

  addEventListener("popstate", (event) => {
    if (!overlay) return;
    if (event.state && event.state.reader) openReader(event.state.reader, false);
    else hideReader();
  });
  addEventListener("keydown", (event) => {
    if (event.key === "Escape" && overlay && !overlay.hidden) {
      if (event.target.matches && event.target.matches("[data-code-box]")) return; // keep the code
      closeReader();
    }
  });

  // A standalone /i/<key> page: opening it is a view. Not when a grade's form
  // post lands back here (#137): the view would reschedule over the grade.
  if (!overlay) {
    const standalone = document.querySelector("[data-reader]");
    const justGraded = new URLSearchParams(location.search).has("graded");
    if (standalone && !justGraded) markSeen(standalone.dataset.key, { now: true });
  }

  // --- Prep cards (#137): steps, "Show all", drills, grades --------------------------
  // Steps are nested <details>, so they reveal without JS. JS keeps an open
  // step from folding back up (taking every later step with it), opens them
  // all for "Show all", and posts a grade or a drill's pick in place.
  function openStates(reader) {
    return [...reader.querySelectorAll("details.step, details.answer")].map((d) => d.open);
  }
  function reopen(states) {
    const reader = document.querySelector("[data-reader]");
    if (!reader || !states) return;
    reader.querySelectorAll("details.step, details.answer").forEach((d, i) => {
      if (states[i]) d.open = true;
    });
  }

  document.addEventListener("click", (event) => {
    const showAll = event.target.closest("[data-steps-all]");
    if (showAll) {
      event.preventDefault();
      showAll
        .closest("[data-steps]")
        .querySelectorAll("details.step")
        .forEach((step) => (step.open = true));
      return;
    }
    const summary = event.target.closest("details.step > summary");
    if (summary && summary.parentElement.open) event.preventDefault();
  });

  // Once a step opens: a drill's answer is out, so its options are done; and
  // with every step open, "Show all" has nothing left to show.
  document.addEventListener(
    "toggle",
    (event) => {
      const step = event.target;
      if (!(step instanceof Element) || !step.matches("details.step") || !step.open) return;
      const steps = step.closest("[data-steps]");
      if (!steps) return;
      if (step === steps.querySelector("details.step")) {
        steps.querySelectorAll(".options button").forEach((button) => (button.disabled = true));
      }
      if (![...steps.querySelectorAll("details.step")].some((d) => !d.open)) {
        const bar = steps.querySelector(".steps-bar");
        if (bar) bar.remove();
      }
    },
    true,
  );

  document.addEventListener("submit", async (event) => {
    const form = event.target;
    if (!form.matches("form[data-grade]")) return;
    event.preventDefault();
    if (form.dataset.busy) return;
    form.dataset.busy = "1";
    const button = event.submitter;
    const body = new URLSearchParams();
    if (button && button.name) body.set(button.name, button.value);
    const swap = form.closest(form.dataset.grade === "steps" ? "[data-steps]" : "[data-grade-box]");
    const buttons = [...form.querySelectorAll("button")];
    buttons.forEach((b) => (b.disabled = true));
    try {
      const res = await fetch(form.action, {
        method: "POST",
        body,
        headers: { "X-Requested-With": "fetch" },
      });
      if (!res.ok) throw new Error(String(res.status));
      const tpl = document.createElement("template");
      tpl.innerHTML = await res.text();
      const fresh = tpl.content.querySelector("[data-steps], [data-grade-box]");
      swap.replaceWith(tpl.content);
      const box = fresh && (fresh.matches("[data-grade-box]") ? fresh : fresh.querySelector("[data-grade-box]"));
      if (box) box.scrollIntoView({ block: "nearest", behavior: "smooth" });
    } catch {
      delete form.dataset.busy;
      buttons.forEach((b) => (b.disabled = false));
      if (button && button.name) {
        const field = document.createElement("input");
        field.type = "hidden";
        field.name = button.name;
        field.value = button.value;
        form.append(field);
      }
      form.submit(); // the plain post grades it and comes back to the reader
    }
  });

  // --- Code it (#164): a small Python editor on DSA problem cards --------------------
  // A textarea that indents like an editor (Tab, Shift+Tab, Enter keeps the
  // indent and adds one after ":", Backspace removes a whole indent), runs
  // with Cmd/Ctrl+Enter, and keeps an unsent draft on this device until a run
  // saves it on the server.
  const INDENT = "    ";
  const draftKey = (pad) => "code:" + pad.dataset.key;

  function insert(box, text) {
    box.focus();
    // execCommand keeps the browser's undo history; setRangeText is the fallback.
    if (!document.execCommand || !document.execCommand("insertText", false, text)) {
      box.setRangeText(text, box.selectionStart, box.selectionEnd, "end");
    }
    box.dispatchEvent(new Event("input", { bubbles: true }));
  }

  function lineStart(value, at) {
    return value.lastIndexOf("\n", at - 1) + 1;
  }

  function shiftLines(box, dedent) {
    const { value, selectionStart: from, selectionEnd: to } = box;
    const start = lineStart(value, from);
    const end = to > from && value[to - 1] === "\n" ? to - 1 : to;
    const lines = value.slice(start, end).split("\n");
    const changed = lines.map((line) =>
      dedent ? line.replace(/^ {1,4}/, "") : line.length ? INDENT + line : line,
    );
    box.setSelectionRange(start, end);
    insert(box, changed.join("\n"));
    box.setSelectionRange(start, start + changed.join("\n").length);
  }

  function saveDraft(box) {
    const pad = box.closest("[data-code]");
    try {
      localStorage.setItem(draftKey(pad), JSON.stringify({ code: box.value, at: new Date().toISOString() }));
    } catch {}
  }

  function codeReady() {
    document.querySelectorAll("[data-code]").forEach((pad) => {
      const box = pad.querySelector("[data-code-box]");
      if (!box || pad.dataset.ready) return;
      pad.dataset.ready = "1";
      // Side by side with the problem on a wide screen: open from the start.
      if (pad.closest(".dsa-code") && matchMedia("(min-width: 1100px)").matches) pad.open = true;
      let draft = null;
      try {
        draft = JSON.parse(localStorage.getItem(draftKey(pad)) || "null");
      } catch {}
      // A draft typed here after the last run (on any device) wins.
      if (draft && draft.code !== box.value && (!pad.dataset.ranAt || draft.at > pad.dataset.ranAt)) {
        box.value = draft.code;
        pad.open = true;
      }
    });
  }

  document.addEventListener("input", (event) => {
    if (event.target.matches("[data-code-box]")) saveDraft(event.target);
  });

  document.addEventListener("keydown", (event) => {
    const box = event.target;
    if (!box.matches || !box.matches("[data-code-box]") || event.isComposing) return;
    const { value, selectionStart: from, selectionEnd: to } = box;
    if (event.key === "Enter" && (event.metaKey || event.ctrlKey)) {
      event.preventDefault();
      box.form.requestSubmit(box.form.querySelector(".run-btn"));
    } else if (event.key === "Tab" && !event.altKey && !event.metaKey && !event.ctrlKey) {
      event.preventDefault();
      if (event.shiftKey || value.slice(from, to).includes("\n")) shiftLines(box, event.shiftKey);
      else insert(box, INDENT.slice((from - lineStart(value, from)) % 4));
    } else if (event.key === "Enter" && !event.shiftKey && !event.altKey) {
      event.preventDefault();
      const line = value.slice(lineStart(value, from), from);
      let indent = line.match(/^ */)[0];
      if (/:\s*(#.*)?$/.test(line)) indent += INDENT;
      else if (/^\s*(return|pass|break|continue|raise)\b/.test(line)) indent = indent.slice(4);
      insert(box, "\n" + indent);
    } else if (event.key === "Backspace" && from === to && from > 0) {
      const before = value.slice(lineStart(value, from), from);
      if (before.length && /^ +$/.test(before)) {
        event.preventDefault();
        const drop = before.length % 4 || 4;
        box.setSelectionRange(from - drop, from);
        insert(box, "");
      }
    }
  });

  document.addEventListener("click", (event) => {
    const reset = event.target.closest("[data-code-reset]");
    if (!reset) return;
    const pad = reset.closest("[data-code]");
    const box = pad.querySelector("[data-code-box]");
    const starter = pad.querySelector("template[data-starter]").content.textContent;
    if (box.value !== starter && !confirm("Replace your code with the starter code?")) return;
    box.select();
    insert(box, starter);
    box.setSelectionRange(0, 0);
  });

  document.addEventListener("submit", async (event) => {
    const form = event.target;
    if (!form.matches("form[data-code-form]")) return;
    event.preventDefault();
    if (form.dataset.busy) return;
    form.dataset.busy = "1";
    const pad = form.closest("[data-code]");
    const box = form.querySelector("[data-code-box]");
    const button = form.querySelector(".run-btn");
    const out = pad.querySelector("[data-run-out]");
    button.disabled = true;
    button.textContent = "Running…";
    try {
      const res = await fetch(form.action, {
        method: "POST",
        body: new URLSearchParams({ code: box.value }),
        headers: { "X-Requested-With": "fetch" },
      });
      if (![200, 400].includes(res.status)) throw new Error(String(res.status));
      const tpl = document.createElement("template");
      tpl.innerHTML = await res.text();
      const fresh = tpl.content.querySelector("[data-code]");
      const caret = [box.selectionStart, box.selectionEnd, box.scrollTop];
      pad.replaceWith(fresh);
      const next = fresh.querySelector("[data-code-box]");
      next.setSelectionRange(caret[0], caret[1]);
      next.scrollTop = caret[2];
      if (res.ok) {
        try {
          localStorage.removeItem(draftKey(fresh));
        } catch {}
      }
      codeReady();
      fresh.querySelector("[data-run-out]").scrollIntoView({ block: "nearest", behavior: "smooth" });
    } catch {
      delete form.dataset.busy;
      button.disabled = false;
      button.textContent = "Run tests";
      out.innerHTML = "";
      const note = document.createElement("p");
      note.className = "run-summary is-fail";
      note.textContent = "Couldn't run it. Check the connection and try again.";
      out.append(note);
    }
  });
  codeReady(); // a standalone reader page

  // --- The assistant (#173) ----------------------------------------------------------
  // On the Assistant page a message or an Undo posts in place and the thread
  // is swapped; while a reply is pending the thread is polled. Elsewhere (the
  // Today panel, the Today page) the form posts normally and lands there.
  let aiTimer = null;
  function aiSwap(html) {
    const thread = document.querySelector("[data-ai-thread]");
    if (!thread) return;
    const tpl = document.createElement("template");
    tpl.innerHTML = html;
    const fresh = tpl.content.querySelector("[data-ai-thread]");
    if (!fresh) return;
    thread.replaceWith(fresh);
    aiPoll();
  }
  function aiPoll() {
    clearTimeout(aiTimer);
    if (!document.querySelector("[data-ai-thread][data-ai-poll]")) return;
    aiTimer = setTimeout(async () => {
      try {
        const res = await fetch("/assistant?partial=1", { headers: { "X-Requested-With": "fetch" } });
        if (res.ok) aiSwap(await res.text());
        else aiPoll();
      } catch {
        aiPoll();
      }
    }, 4000);
  }
  document.addEventListener("submit", async (event) => {
    const form = event.target;
    const onPage = document.querySelector("[data-ai-thread]");
    if (!onPage || !form.matches("form[data-ai-form], form[data-ai-undo]")) return;
    event.preventDefault();
    if (form.dataset.busy) return;
    form.dataset.busy = "1";
    const buttons = [...form.querySelectorAll("button")];
    buttons.forEach((b) => (b.disabled = true));
    try {
      const res = await fetch(form.action, {
        method: "POST",
        body: new URLSearchParams(new FormData(form)),
        headers: { "X-Requested-With": "fetch" },
      });
      if (![200, 400, 429].includes(res.status)) throw new Error(String(res.status));
      aiSwap(await res.text());
      const box = form.querySelector("[data-ai-box]");
      if (box && res.ok) box.value = "";
      const latest = document.getElementById("latest");
      if (latest) latest.scrollIntoView({ block: "end", behavior: "smooth" });
    } catch {
      toast("Couldn't send that. Try again.");
    } finally {
      delete form.dataset.busy;
      buttons.forEach((b) => (b.disabled = false));
    }
  });
  document.addEventListener("keydown", (event) => {
    const box = event.target;
    if (box.matches && box.matches("[data-ai-box]") && event.key === "Enter" && (event.metaKey || event.ctrlKey)) {
      event.preventDefault();
      box.form.requestSubmit(box.form.querySelector(".ai-send"));
    }
  });
  if (document.querySelector("[data-ai-thread]")) {
    aiPoll();
    const latest = document.getElementById("latest");
    if (latest && location.hash !== "") latest.scrollIntoView({ block: "end" });
  }

  // --- Clicks: menus, share, copy, text size, open/close reader ---------------------
  function closeMenus(except) {
    document.querySelectorAll("details.menu[open]").forEach((menu) => {
      if (menu !== except) menu.open = false;
    });
  }

  document.addEventListener("click", (event) => {
    const target = event.target;
    closeMenus(target.closest("details.menu"));
    const shareButton = target.closest("[data-share]");
    if (shareButton) {
      event.preventDefault();
      share(shareButton);
      return;
    }
    const copyButton = target.closest("[data-copy]");
    if (copyButton) {
      event.preventDefault();
      closeMenus();
      copy(copyButton.dataset.copy);
      return;
    }
    if (target.closest("[data-textsize]")) {
      event.preventDefault();
      cycleTextSize();
      return;
    }
    if (target.closest("[data-close]") && overlay && !overlay.hidden) {
      event.preventDefault();
      closeReader();
      return;
    }
    const opener = target.closest("a[data-open]");
    const plainClick =
      event.button === 0 && !event.metaKey && !event.ctrlKey && !event.shiftKey && !event.altKey;
    if (opener && overlay && plainClick) {
      event.preventDefault();
      openReader(opener.getAttribute("href"));
    }
  });

  // --- Save / hide in place --------------------------------------------------------
  async function refreshCard(key) {
    const card = feedCard(key);
    if (!card) return;
    const url = new URL(`/card/${encodeURIComponent(key)}`, location.href);
    const view = feed.dataset.view;
    if (view === "for-you" || view === "interview") url.searchParams.set("v", view);
    url.searchParams.set("next", feed.dataset.next || "/");
    try {
      const res = await fetch(url);
      if (res.ok) card.outerHTML = await res.text();
      watch();
    } catch {
      /* the card refreshes on the next load anyway */
    }
  }

  document.addEventListener("submit", async (event) => {
    const form = event.target;
    if (!form.matches("form[data-action]")) return;
    event.preventDefault();
    const owner = form.closest("[data-key]");
    const key = owner && owner.dataset.key;
    const inReader = Boolean(form.closest("[data-reader]"));
    const target = form.hasAttribute("data-swap-card")
      ? feedCard(key)
      : form.closest("[data-swap]");
    try {
      const res = await fetch(form.action, {
        method: "POST",
        headers: { "X-Requested-With": "fetch" },
      });
      if (!res.ok) throw new Error(String(res.status));
      const html = await res.text();
      // Re-rendering the reader (e.g. after Save) keeps revealed steps open.
      const opened = target && target.matches("[data-reader]") ? openStates(target) : null;
      if (target) target.outerHTML = html;
      reopen(opened);
      closeMenus();
      if (form.hasAttribute("data-close-reader")) {
        if (overlay && !overlay.hidden) closeReader();
        else location.href = "/";
      } else if (inReader) {
        refreshCard(key);
      }
      watch();
    } catch {
      form.submit(); // actions are idempotent, so a plain post is a safe fallback
    }
  });

  // --- Ask about this: post a question, then refresh the thread until answered ------
  // Claude answers on the Mac (maybe much later; Telegram says when). While a
  // question is open, the thread is re-fetched every ASK_POLL_MS. Only the
  // thread is replaced, so a question being typed is never lost.
  const ASK_POLL_MS = 10_000;
  let askTimer = null;

  function swapThread(section, html) {
    const tpl = document.createElement("template");
    tpl.innerHTML = html;
    const fresh = tpl.content.querySelector("[data-ask]");
    if (!fresh || !section.isConnected) return;
    if (fresh.dataset.askMode !== section.dataset.askMode) {
      // A mock interview ended or failed to start (#133): the composer changes
      // too, so the whole box is swapped.
      section.replaceWith(fresh);
      askReady();
      return;
    }
    section.querySelector("[data-ask-thread]").replaceWith(fresh.querySelector("[data-ask-thread]"));
    if (fresh.dataset.askPoll) section.dataset.askPoll = fresh.dataset.askPoll;
    else delete section.dataset.askPoll;
  }

  function pollAsk() {
    clearTimeout(askTimer);
    if (!document.querySelector("[data-ask][data-ask-poll]")) return;
    askTimer = setTimeout(async () => {
      const section = document.querySelector("[data-ask][data-ask-poll]");
      if (!section) return;
      if (!document.hidden) {
        try {
          const res = await fetch(section.dataset.askPoll, { headers: { "X-Requested-With": "fetch" } });
          if (res.ok) swapThread(section, await res.text());
        } catch {
          /* offline or server restarting; try again next tick */
        }
      }
      pollAsk();
    }, ASK_POLL_MS);
  }
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden) pollAsk();
  });

  // The composer grows with its text; its send button is off while it's empty
  // (without JS the button stays on and `required` guards the post).
  function fitComposer(box) {
    const send = box.form && box.form.querySelector(".send");
    if (send && !box.form.dataset.sending) send.disabled = !box.value.trim();
    box.style.height = "40px";
    box.style.height = Math.min(box.scrollHeight, 160) + "px";
  }
  function askReady() {
    document.querySelectorAll("[data-ask-box]").forEach(fitComposer);
    pollAsk();
  }
  document.addEventListener("input", (event) => {
    if (event.target.matches("[data-ask-box]")) fitComposer(event.target);
  });
  document.addEventListener("keydown", (event) => {
    const box = event.target;
    if (box.matches("[data-ask-box]") && event.key === "Enter" && (event.metaKey || event.ctrlKey)) {
      event.preventDefault();
      box.form.requestSubmit(box.form.querySelector(".send"));
    }
  });

  // Asking, and the mock interview's buttons (#133): the button pressed says
  // what to do (its name/value is posted) and what to toast.
  document.addEventListener("submit", async (event) => {
    const form = event.target;
    if (!form.matches("form[data-ask-form]")) return;
    event.preventDefault();
    const section = form.closest("[data-ask]");
    const buttons = [...form.querySelectorAll("button")];
    const submitter = event.submitter || buttons[0];
    if (form.dataset.sending || (submitter && submitter.disabled)) return;
    form.dataset.sending = "1";
    buttons.forEach((b) => (b.disabled = true));
    const body = new URLSearchParams(new FormData(form));
    if (submitter && submitter.name) body.set(submitter.name, submitter.value);
    try {
      const res = await fetch(form.action, {
        method: "POST",
        body,
        headers: { "X-Requested-With": "fetch" },
      });
      if (![200, 400, 409, 429].includes(res.status)) throw new Error(String(res.status));
      section.outerHTML = await res.text(); // the thread with the new turn, or the error
      if (res.ok) {
        toast((submitter && submitter.dataset.toast) || "Asked. Telegram will ping you when it's answered.");
      }
      askReady();
    } catch {
      delete form.dataset.sending;
      buttons.forEach((b) => (b.disabled = false));
      const box = form.querySelector("[data-ask-box]");
      if (box) fitComposer(box);
      toast("Couldn't send that. Try again.");
    }
  });
  askReady(); // a standalone reader page (maybe with an open question)

  // --- Rate it: 👍 / 👎, then "why?" (issue #126) -------------------------------------
  // 👎 on a card folds it into an undo note; 👎 at the end of an item in the
  // overlay does the same to its card and closes the reader. Either way a sheet
  // then asks why (optional), which Claude sees when writing new items.
  const REASONS = [
    ["basic", "Too basic"],
    ["irrelevant", "Not relevant to me"],
    ["wrong", "Wrong or outdated"],
    ["repeat", "Repeats another"],
  ];
  let whySheet = null;

  function closeWhy() {
    if (!whySheet) return;
    const { sheet, backdrop } = whySheet;
    whySheet = null;
    sheet.classList.remove("open");
    backdrop.remove();
    setTimeout(() => sheet.remove(), 250);
  }

  function askWhy(key, source, kinds) {
    closeWhy();
    const backdrop = document.createElement("div");
    backdrop.className = "sheet-backdrop";
    const sheet = document.createElement("div");
    sheet.className = "sheet";
    sheet.setAttribute("role", "dialog");
    sheet.setAttribute("aria-label", "Why wasn't it useful?");
    sheet.innerHTML =
      '<div class="sheet-grab"></div><h2>Why wasn’t it useful?</h2>' +
      '<p class="sheet-sub">Optional. Claude uses this to write better items.</p>' +
      '<div class="why-chips"></div><div class="sheet-row">' +
      '<button type="button" class="sheet-skip">Skip</button>' +
      '<button type="button" class="sheet-done">Done</button></div>';
    const chips = sheet.querySelector(".why-chips");
    const add = (code, text, wide) => {
      const chip = document.createElement("button");
      chip.type = "button";
      chip.className = "why-chip" + (wide ? " is-wide" : "");
      chip.dataset.code = code;
      chip.setAttribute("aria-pressed", "false");
      chip.textContent = text;
      chips.append(chip);
    };
    REASONS.forEach(([code, text]) => add(code, text));
    if (source) add("source", `Fewer from ${source}`, true);
    if (kinds) add("type", `Fewer ${kinds}`, true);
    chips.addEventListener("click", (event) => {
      const chip = event.target.closest(".why-chip");
      if (!chip) return;
      chip.setAttribute("aria-pressed", chip.getAttribute("aria-pressed") === "true" ? "false" : "true");
    });
    backdrop.addEventListener("click", closeWhy);
    sheet.querySelector(".sheet-skip").addEventListener("click", closeWhy);
    sheet.querySelector(".sheet-done").addEventListener("click", async () => {
      const codes = [...chips.querySelectorAll('[aria-pressed="true"]')].map((c) => c.dataset.code);
      closeWhy();
      if (!codes.length) return;
      try {
        const res = await fetch(`/items/${encodeURIComponent(key)}/reasons`, {
          method: "POST",
          body: new URLSearchParams({ reasons: codes.join(",") }),
          headers: { "X-Requested-With": "fetch" },
        });
        if (!res.ok) throw new Error(String(res.status));
        toast("Thanks. Claude will write fewer like this.");
      } catch {
        toast("Couldn't save that. Try again.");
      }
    });
    document.body.append(backdrop, sheet);
    whySheet = { sheet, backdrop };
    requestAnimationFrame(() => requestAnimationFrame(() => sheet.classList.add("open")));
  }
  addEventListener("keydown", (event) => {
    if (event.key === "Escape" && whySheet) closeWhy();
  });

  document.addEventListener("submit", async (event) => {
    const form = event.target;
    if (!form.matches("form[data-rate]")) return;
    event.preventDefault();
    if (form.dataset.busy) return;
    form.dataset.busy = "1";
    const kind = form.dataset.rate; // up | down | undo
    const owner = form.closest("[data-key]");
    const key = owner && owner.dataset.key;
    const box = form.closest("[data-rate-box]");
    const fromOverlay = Boolean(box && overlay && !overlay.hidden && overlay.contains(form));
    const removeFromOverlay = kind === "down" && fromOverlay;
    const url = new URL(form.action, location.href);
    if (removeFromOverlay) url.searchParams.set("as", "card");
    try {
      const res = await fetch(url, { method: "POST", headers: { "X-Requested-With": "fetch" } });
      if (!res.ok) throw new Error(String(res.status));
      const html = await res.text();
      if (removeFromOverlay) {
        const card = feedCard(key);
        if (card) card.outerHTML = html;
        closeReader();
      } else if (box) {
        box.outerHTML = html;
      } else {
        const card = form.closest("[data-swap]");
        if (card) card.outerHTML = html;
      }
      if (kind === "down") askWhy(key, form.dataset.source, form.dataset.kinds);
      watch();
    } catch {
      delete form.dataset.busy;
      form.submit(); // rating is idempotent, so a plain post is a safe fallback
    }
  });


  // --- Prep mode switch (#132): flip it at once; the plain post reloads For you ---
  document.addEventListener("submit", (event) => {
    const form = event.target;
    if (!form.matches("form[data-prep-switch]")) return;
    const button = form.querySelector('[role="switch"]');
    if (button) {
      button.setAttribute("aria-checked", button.getAttribute("aria-checked") === "true" ? "false" : "true");
    }
  });

  // --- "N new insights" pill ----------------------------------------------------------
  const fresh = document.getElementById("fresh");
  const opened = feed && feed.dataset.opened;
  if (opened && fresh) {
    const poll = async () => {
      if (document.hidden) return;
      try {
        const res = await fetch("/new-count?since=" + encodeURIComponent(opened));
        const { count } = await res.json();
        if (count > 0) {
          fresh.textContent = `↑ ${count} new insight${count === 1 ? "" : "s"}`;
          fresh.hidden = false;
        }
      } catch {
        /* offline or server restarting; try again next tick */
      }
    };
    setInterval(poll, 60_000);
    document.addEventListener("visibilitychange", poll);
  }

  // --- Swipe between tabs (#152) ------------------------------------------------------
  // A sideways swipe on the page moves to the next or previous tab, as in the
  // YouTube app: the feed follows the finger a little, then slides out. Swipes
  // that start on something that scrolls sideways (chips, code, tables), in the
  // reader or a sheet, in a text field, or at a screen edge (the browser's own
  // back gesture) are left alone, and so is anything mostly vertical.
  const tabLinks = [...document.querySelectorAll(".tabs .tab")];
  const tabIndex = tabLinks.findIndex((tab) => tab.classList.contains("on"));
  if (feed && tabIndex >= 0 && "ontouchstart" in window) {
    const EDGE = 24; // px from either side left to the browser
    const LOCK = 12; // px before deciding sideways or vertical
    const COMMIT = 70; // px sideways that switches the tab
    const RATIO = 1.5; // sideways must beat vertical by this much
    const calm = matchMedia("(prefers-reduced-motion: reduce)").matches;
    let swipe = null;

    const scrollsSideways = (el) => {
      for (; el && el !== document.body; el = el.parentElement) {
        if (el.scrollWidth > el.clientWidth + 1) {
          const { overflowX } = getComputedStyle(el);
          if (overflowX === "auto" || overflowX === "scroll") return true;
        }
      }
      return false;
    };
    const neighbour = (dx) => tabLinks[tabIndex + (dx < 0 ? 1 : -1)] || null;
    const settle = () => {
      feed.style.transition = "transform .18s ease, opacity .18s ease";
      feed.style.transform = "";
      feed.style.opacity = "";
    };

    document.addEventListener(
      "touchstart",
      (event) => {
        swipe = null;
        if (event.touches.length !== 1 || (overlay && !overlay.hidden) || whySheet) return;
        const touch = event.touches[0];
        if (touch.clientX < EDGE || touch.clientX > innerWidth - EDGE) return;
        const target = event.target;
        if (target.closest("input, textarea, select, details.menu[open], .sheet")) return;
        if (scrollsSideways(target)) return;
        swipe = { x: touch.clientX, y: touch.clientY, axis: null };
      },
      { passive: true },
    );

    document.addEventListener(
      "touchmove",
      (event) => {
        if (!swipe || swipe.axis === "y") return;
        const touch = event.touches[0];
        const dx = touch.clientX - swipe.x;
        const dy = touch.clientY - swipe.y;
        if (!swipe.axis) {
          if (Math.abs(dx) < LOCK && Math.abs(dy) < LOCK) return;
          swipe.axis = Math.abs(dx) > RATIO * Math.abs(dy) ? "x" : "y";
          if (swipe.axis === "y") return;
        }
        if (calm || !neighbour(dx)) return; // nothing that way: no drag
        feed.style.transition = "none";
        feed.style.transform = `translateX(${dx * 0.35}px)`;
        feed.style.opacity = String(1 - Math.min(Math.abs(dx) / 900, 0.25));
      },
      { passive: true },
    );

    document.addEventListener(
      "touchend",
      (event) => {
        if (!swipe) return;
        const { axis, x, y } = swipe;
        swipe = null;
        if (axis !== "x") return;
        const touch = event.changedTouches[0];
        const dx = touch.clientX - x;
        const dy = touch.clientY - y;
        const next = neighbour(dx);
        if (!next || Math.abs(dx) < COMMIT || Math.abs(dx) < RATIO * Math.abs(dy)) {
          settle();
          return;
        }
        tabLinks.forEach((tab) => tab.classList.toggle("on", tab === next));
        if (calm) {
          location.href = next.href;
          return;
        }
        feed.style.transition = "transform .16s ease-in, opacity .16s ease-in";
        feed.style.transform = `translateX(${dx < 0 ? -40 : 40}%)`;
        feed.style.opacity = "0";
        setTimeout(() => (location.href = next.href), 140);
      },
      { passive: true },
    );
    document.addEventListener("touchcancel", () => {
      swipe = null;
      settle();
    });

    // Back to this page from the next tab (the browser's page cache): show it
    // as it was, not mid-slide.
    addEventListener("pageshow", (event) => {
      if (!event.persisted) return;
      feed.style.transition = "none";
      feed.style.transform = "";
      feed.style.opacity = "";
      tabLinks.forEach((tab, i) => tab.classList.toggle("on", i === tabIndex));
    });
  }
  // --- Tailoring: preview the resume chosen in the dropdown (#230) --------------------
  const peek = document.querySelector("[data-peek]");
  const peekSelect = document.getElementById("tailor-resume");
  if (peek && peekSelect) {
    peekSelect.addEventListener("change", () => {
      const option = peekSelect.selectedOptions[0];
      if (!option) return;
      const id = encodeURIComponent(option.value);
      const label = option.dataset.label || option.textContent;
      const img = peek.querySelector("[data-peek-img]");
      img.src = `/resume/${id}.png`;
      img.alt = `Page 1 of ${label}`;
      peek.querySelectorAll("[data-peek-link]").forEach((a) => (a.href = `/resume/${id}.pdf`));
      peek.querySelector("[data-peek-label]").textContent = label;
      const isPick = option.value === peek.dataset.pick;
      peek.querySelectorAll("[data-peek-pick]").forEach((el) => (el.hidden = !isPick));
      peek.open = true;
    });
  }
})();

// --- Slide strips in cards (#157) ---------------------------------------------
// Keep each strip's n/N counter and dots in step with the swipe. Scroll events
// don't bubble, so one capturing listener covers cards added by "load more".
document.addEventListener(
  "scroll",
  (event) => {
    const strip = event.target;
    if (!(strip instanceof Element) || !strip.matches("[data-slides]")) return;
    if (strip._slideFrame) return;
    strip._slideFrame = requestAnimationFrame(() => {
      strip._slideFrame = 0;
      const total = strip.children.length;
      const index = Math.min(total - 1, Math.max(0, Math.round(strip.scrollLeft / (strip.clientWidth || 1))));
      const cover = strip.parentElement;
      const count = cover.querySelector("[data-slide-count]");
      if (count) count.textContent = `${index + 1}/${total}`;
      const dots = cover.nextElementSibling;
      if (dots && dots.classList.contains("slide-dots")) {
        [...dots.children].forEach((dot, n) => dot.classList.toggle("on", n === index));
      }
    });
  },
  { capture: true, passive: true },
);

// --- Installed app (#154) ------------------------------------------------------
// The service worker makes the feed installable from Chrome on Android and lets
// it open offline. Browsers only allow it over HTTPS (or localhost), so on the
// plain-HTTP address this quietly does nothing.
if ("serviceWorker" in navigator && window.isSecureContext) {
  addEventListener("load", () => {
    navigator.serviceWorker.register("/sw.js").catch(() => {});
  });
}
