// Injected into the Slack page over CDP. Finds message text in the source
// language (Russian or English, per config.sourceScript), asks the
// Python side to translate it (via the __translate binding), and shows the
// result in a separate element under the original. Never edits Slack's own
// nodes and never touches the message composer.
//
// CONFIG is replaced by the Python side with a JSON object before injection.
(function () {
  "use strict";
  const CONFIG = __SLACK_TRANSLATE_CONFIG__;

  // All Slack DOM selectors live here: Slack changes them between releases.
  const SEL = {
    // Message text, and the text of a shared/forwarded message card.
    messageText: '[data-qa="message-text"], [data-qa="message_attachment_slack_msg_text"]',
    // Not part of the message itself; dropped before translating.
    ignore: ".c-message__edited_label, .c-rich_text_expand_button",
    // Parts of a message that must stay unchanged; swapped for placeholders.
    keep: [
      "pre",
      "code",
      "a",
      '[data-qa="message_user_mention"]',
      '[data-qa="message_channel_mention"]',
      ".c-member_slug",
      ".c-channel_entity",
      ".c-mrkdwn__broadcast",
      ".c-emoji",
      "img",
    ].join(","),
    // Never read from or touch anything inside these.
    composer: '[contenteditable="true"], .ql-editor, [data-qa="message_input"]',
  };

  const MARK = "data-st-translation"; // on every element we insert
  const HIDDEN = "data-st-hidden"; // on Slack message text we have hidden
  const CYRILLIC = /[\u0400-\u04FF]/;
  const CYRILLIC_ALL = /[\u0400-\u04FF]/g;
  const LATIN_ALL = /[A-Za-z]/g;

  // Does text need translating? Russian source: any Cyrillic at all. English
  // source: at least three Latin letters (so "ok" is left alone), and more
  // Latin than Cyrillic (so Russian with an English word or two is too).
  function needsTranslation(text) {
    if (CONFIG.sourceScript !== "latin") return CYRILLIC.test(text);
    const latin = (text.match(LATIN_ALL) || []).length;
    const cyrillic = (text.match(CYRILLIC_ALL) || []).length;
    return latin >= 3 && latin > cyrillic;
  }

  // Already injected (the Python side reconnected or was updated): remove the
  // old copy, including its translations, and start fresh.
  if (window.__slackTranslate) window.__slackTranslate.destroy();

  let config = CONFIG;
  let visible = true;
  let nextId = 1;
  const cache = new Map(); // source text -> {text} | {error, at}
  const RETRY_FAILED_MS = 120000;
  const inFlight = new Set(); // source texts awaiting a reply
  const pending = new Map(); // request id -> source text
  const expanded = new Set(); // source texts whose original the user opened

  function currentChannelId() {
    // /client/<TEAM>/<CHANNEL>[/thread/...]
    const parts = location.pathname.split("/");
    return parts[1] === "client" ? parts[3] || "" : "";
  }

  // Text of a message with the "keep" parts replaced by ⟦n⟧ placeholders.
  // Code (blocks or inline) in the source language is translated on its own,
  // as a separate text, when config.translateCode is on: people often quote
  // prose in code blocks. Returns null if there is nothing to translate.
  //   prose:  the message text with placeholders
  //   kept:   [{node, text}], text set when that code is to be translated
  //   texts:  every text that needs a translation (prose and/or code)
  //   key:    identifies this exact content, for "is the box up to date"
  function extract(el) {
    const clone = el.cloneNode(true);
    clone.querySelectorAll("[" + MARK + "]," + SEL.ignore).forEach((n) => n.remove());
    const kept = [];
    // Matches come in document order, so an outer match (a <pre>) is replaced
    // first and anything inside it is then no longer in the clone.
    clone.querySelectorAll(SEL.keep).forEach((n) => {
      if (!clone.contains(n)) return;
      // Keep the node itself: the translation shows a copy of it, so links stay
      // clickable and mentions, code and emoji keep Slack's styling.
      const token = "\u27E6" + kept.length + "\u27E7";
      let text = null;
      if (config.translateCode && n.matches("pre, code")) {
        const t = textWithBreaks(n).trim();
        if (needsTranslation(t)) text = t;
      }
      kept.push({ node: n, text });
      const isBlock = n.tagName === "PRE";
      n.replaceWith(document.createTextNode(isBlock ? "\n" + token + "\n" : token));
    });
    // innerText keeps line breaks; the clone is detached, so walk it instead.
    const prose = textWithBreaks(clone).replace(/\n{3,}/g, "\n\n").trim();
    const proseNeeds = needsTranslation(prose.replace(/\u27E6\d+\u27E7/g, ""));
    const texts = [];
    if (proseNeeds) texts.push(prose);
    kept.forEach((k) => { if (k.text) texts.push(k.text); });
    if (!texts.length) return null;
    return { prose, proseNeeds, kept, texts, key: [prose, ...texts].join("\u241E") };
  }

  function textWithBreaks(node) {
    let out = "";
    node.childNodes.forEach((c) => {
      if (c.nodeType === Node.TEXT_NODE) out += c.nodeValue;
      else if (c.nodeType === Node.ELEMENT_NODE) {
        if (c.tagName === "BR") { out += "\n"; return; }
        const block = /^(DIV|P|LI|UL|OL|BLOCKQUOTE|PRE)$/.test(c.tagName) ||
          c.classList.contains("p-rich_text_section");
        if (block && out && !out.endsWith("\n")) out += "\n";
        if (c.tagName === "LI") out += "• ";
        out += textWithBreaks(c);
        if (block && !out.endsWith("\n")) out += "\n";
      }
    });
    return out;
  }

  // Copy of a kept Slack node (from the detached clone made in extract).
  // Slack rendered and sanitised it; no HTML strings are parsed here.
  // For code that was translated, the copy keeps Slack's code styling but
  // holds the translation (set with textContent, never parsed as HTML).
  function copyKept(k) {
    const c = k.node.cloneNode(true);
    c.removeAttribute("id");
    c.querySelectorAll("[id]").forEach((x) => x.removeAttribute("id"));
    if (k.text) c.textContent = cache.get(k.text).text;
    return c;
  }

  // The translated text as DOM, with each ⟦n⟧ replaced by a copy of the kept node.
  function restore(translated, kept) {
    const frag = document.createDocumentFragment();
    const re = /\u27E6\s*(\d+)\s*\u27E7/g;
    let last = 0;
    let m;
    while ((m = re.exec(translated))) {
      const k = kept[+m[1]];
      let before = translated.slice(last, m.index);
      last = re.lastIndex;
      if (k && k.node.tagName === "PRE") {
        // A code block is a block already: drop the line breaks around it.
        before = before.replace(/\n$/, "");
        if (translated[last] === "\n") last++;
      }
      frag.append(before, k ? copyKept(k) : m[0]);
    }
    frag.append(translated.slice(last));
    return frag;
  }

  function existingFor(el) {
    const sib = config.position === "below" ? el.nextElementSibling : el.previousElementSibling;
    return sib && sib.hasAttribute(MARK) ? sib : null;
  }

  // The Slack message element a translation box belongs to.
  function originalFor(box) {
    const el = config.position === "below" ? box.previousElementSibling : box.nextElementSibling;
    return el && el.matches(SEL.messageText) ? el : null;
  }

  // Hide or show the original text. Only its inline display style is touched;
  // Slack does not set that itself, and a re-created element starts visible.
  function applyOriginal(el) {
    const box = existingFor(el);
    const hide = visible && config.collapseOriginal && box &&
      box.dataset.stOk === "1" && !expanded.has(box.dataset.stSrc);
    if (hide) {
      el.style.display = "none";
      el.setAttribute(HIDDEN, "");
    } else if (el.hasAttribute(HIDDEN)) {
      el.style.display = "";
      el.removeAttribute(HIDDEN);
    }
  }

  function makeToggle(box, src) {
    const t = document.createElement("span");
    t.setAttribute("role", "button");
    t.tabIndex = 0;
    t.style.cssText = "display:inline-block;margin-left:8px;cursor:pointer;opacity:.6;" +
      "font-size:12px;white-space:nowrap;user-select:none;";
    const label = () => { t.textContent = expanded.has(src) ? config.text.hideOriginal : config.text.showOriginal; };
    label();
    const toggle = (e) => {
      e.preventDefault();
      e.stopPropagation(); // don't let Slack treat it as a click on the message
      if (expanded.has(src)) expanded.delete(src); else expanded.add(src);
      label();
      const el = originalFor(box);
      if (el) applyOriginal(el);
    };
    t.addEventListener("click", toggle);
    t.addEventListener("mousedown", (e) => e.stopPropagation());
    t.addEventListener("keydown", (e) => { if (e.key === "Enter" || e.key === " ") toggle(e); });
    return t;
  }

  // Every text of ex has a cached result. If any part failed, show nothing:
  // the original stays as it is (the reason is in the translator's log) and
  // the translation is retried later.
  function render(el, ex) {
    const src = ex.key;
    const old = existingFor(el);
    if (old) old.remove();
    if (ex.texts.some((t) => cache.get(t).error)) return;
    const result = { text: ex.proseNeeds ? cache.get(ex.prose).text : ex.prose };
    const box = document.createElement("div");
    box.setAttribute(MARK, "");
    box.dataset.stSrc = src;
    box.dataset.stOk = "1";
    // Borrow Slack's own text classes so the translation reads like a message.
    box.className = el.className;
    box.style.cssText = "white-space:pre-wrap;" + (visible ? "" : "display:none;");
    const section = document.createElement("div");
    section.className = "p-rich_text_section";
    const label = document.createElement("span");
    label.style.cssText =
      "display:inline-block;margin-right:6px;padding:0 4px;border-radius:4px;" +
      "font-size:11px;font-weight:700;line-height:16px;vertical-align:1px;" +
      "color:rgba(29,155,209,1);background:rgba(29,155,209,.12);";
    label.textContent = config.label;
    section.appendChild(label);
    section.appendChild(restore(result.text, ex.kept));
    if (config.collapseOriginal) section.appendChild(makeToggle(box, src));
    box.appendChild(section);
    if (config.position === "below") el.after(box);
    else el.before(box);
  }

  function scan() {
    if (!config.enabled) return;
    if (config.skipChannels.includes(currentChannelId())) return;
    document.querySelectorAll(SEL.messageText).forEach((el) => {
      try {
        scanOne(el);
      } catch (e) {
        // A bug here (or a Slack change) must never leave a message hidden.
        try { const old = existingFor(el); if (old) old.remove(); } catch (_) {}
        el.style.display = "";
        el.removeAttribute(HIDDEN);
        console.warn("slack-translate:", e);
      }
    });
  }

  function scanOne(el) {
    if (el.closest(SEL.composer) || el.closest("[" + MARK + "]")) return;
    const ex = extract(el);
    const old = existingFor(el);
    if (!ex) { if (old) old.remove(); applyOriginal(el); return; }
    const done = ex.texts.every(cached);
    if (old && old.dataset.stSrc === ex.key && done) { applyOriginal(el); return; } // up to date
    if (done) { render(el, ex); applyOriginal(el); return; }
    // New, or edited: drop any stale translation and show the original
    // until all parts are translated.
    if (old) old.remove();
    applyOriginal(el);
    ex.texts.forEach((t) => { if (!cached(t)) request(t); });
  }

  // Is there a usable result for text? Failed results expire, to be retried.
  function cached(text) {
    const hit = cache.get(text);
    if (hit && hit.error && Date.now() - hit.at > RETRY_FAILED_MS) {
      cache.delete(text);
      return false;
    }
    return !!hit;
  }

  function request(text) {
    if (inFlight.has(text)) return;
    inFlight.add(text);
    const id = nextId++;
    pending.set(id, text);
    try {
      window.__translate(JSON.stringify({ id, text }));
    } catch (e) {
      // Binding not there (Python side gone). Forget it; retry on next scan.
      inFlight.delete(text);
      pending.delete(id);
    }
  }

  // Called by the Python side with {id, text} or {id, error}.
  function deliver(msg) {
    const src = pending.get(msg.id);
    if (src === undefined) return;
    pending.delete(msg.id);
    inFlight.delete(src);
    cache.set(src, msg.error ? { error: msg.error, at: Date.now() } : { text: msg.text });
    if (msg.error) setTimeout(schedule, RETRY_FAILED_MS + 1000);
    // Rescan rather than render directly: the original element may have been
    // recycled by the virtual list or edited since the request was sent.
    schedule();
  }

  let timer = null;
  function schedule() {
    if (timer) return;
    timer = setTimeout(() => { timer = null; scan(); }, 150);
  }

  function isOurs(node) {
    const el = node.nodeType === Node.ELEMENT_NODE ? node : node.parentElement;
    return !!(el && el.closest("[" + MARK + "]"));
  }

  const observer = new MutationObserver((mutations) => {
    for (const m of mutations) {
      if (isOurs(m.target)) continue;
      const nodes = [...m.addedNodes, ...m.removedNodes];
      if (nodes.length && nodes.every(isOurs)) continue;
      if (nodes.length && nodes.every((n) => n.nodeType === Node.ELEMENT_NODE && n.hasAttribute(MARK))) continue;
      schedule();
      return;
    }
  });

  function setVisible(v) {
    visible = v;
    document.querySelectorAll("[" + MARK + "]").forEach((n) => {
      n.style.display = v ? "" : "none";
    });
    document.querySelectorAll(SEL.messageText).forEach(applyOriginal);
  }

  function onKey(e) {
    const k = config.toggleKey; // e.g. {ctrl:true, alt:true, key:"t"}
    if (e.ctrlKey === !!k.ctrl && e.altKey === !!k.alt && e.shiftKey === !!k.shift &&
        e.metaKey === !!k.meta && (e.key.toLowerCase() === k.key.toLowerCase() ||
        // macOS: Option changes the character (Option+T types "†"), so also
        // match the physical key.
        e.code === "Key" + k.key.toUpperCase())) {
      e.preventDefault();
      setVisible(!visible);
    }
  }

  function start() {
    observer.observe(document.body, { childList: true, subtree: true, characterData: true });
    window.addEventListener("keydown", onKey, true);
    window.addEventListener("popstate", schedule);
    schedule();
  }

  window.__slackTranslate = {
    deliver,
    setVisible,
    destroy() {
      observer.disconnect();
      window.removeEventListener("keydown", onKey, true);
      window.removeEventListener("popstate", schedule);
      document.removeEventListener("DOMContentLoaded", start);
      clearTimeout(timer);
      config = { ...config, enabled: false };
      document.querySelectorAll("[" + MARK + "]").forEach((n) => n.remove());
      document.querySelectorAll("[" + HIDDEN + "]").forEach((n) => {
        n.style.display = "";
        n.removeAttribute(HIDDEN);
      });
      delete window.__slackTranslate;
    },
  };

  if (document.body) start();
  else document.addEventListener("DOMContentLoaded", start, { once: true });
})();
