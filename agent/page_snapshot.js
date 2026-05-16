// Injected into the page. Walks the (light + shadow) DOM, assigns a fresh
// numeric `data-agent-id` to every visible interactive element, and returns
// a structured snapshot the agent can reason about.
//
// Every element carries a `context` field — the compact text of its nearest
// meaningful ancestor (card, row, form group, etc.) — so the agent can
// disambiguate identical buttons across multiple items (e.g. ten
// "Откликнуться" buttons in a vacancy list).
//
// No per-site heuristics or hard-coded selectors — the agent decides what
// to interact with based on text, role, and context.

((opts) => {
  const MAX_ELEMENTS = (opts && opts.maxElements) || 200;
  const TEXT_LIMIT = 120;
  const CONTEXT_LIMIT = 120;
  const PAGE_TEXT_LIMIT = 10000;

  // Elements whose OWN visible text matches these words are rendered fully
  // by the Python renderer (no truncation, context always shown).
  // IMPORTANT: only test entry.text, never ctx — ctx contains nav-bar text on
  // every page which would false-positive on "резюме", "letter", etc.
  const PRIORITY_RE = /сопроводи|приложи|добавить\s+письм|cover\s*letter|attach\s+\w|telegram|откликн|написать\s+(письм|сообщ)/i;

  // Wipe previous IDs so numbering is stable per snapshot.
  document.querySelectorAll("[data-agent-id]").forEach((el) => {
    el.removeAttribute("data-agent-id");
  });

  const INTERACTIVE_TAGS = new Set([
    "A", "BUTTON", "INPUT", "TEXTAREA", "SELECT", "LABEL", "SUMMARY", "OPTION",
  ]);
  const INTERACTIVE_ROLES = new Set([
    "button", "link", "menuitem", "menuitemcheckbox", "menuitemradio",
    "checkbox", "radio", "switch", "tab", "treeitem", "option", "combobox",
    "textbox", "searchbox", "slider", "spinbutton", "listbox",
  ]);

  const isVisible = (el) => {
    if (!el || el.nodeType !== 1) return false;
    if (el.hidden) return false;
    const style = window.getComputedStyle(el);
    if (style.display === "none" || style.visibility === "hidden") return false;
    if (parseFloat(style.opacity || "1") === 0) return false;
    const rect = el.getBoundingClientRect();
    if (rect.width === 0 && rect.height === 0) return false;
    if (rect.bottom < -200 || rect.right < -200) return false;
    if (rect.top > (window.innerHeight + 2000)) return false;
    return true;
  };

  const isInteractive = (el) => {
    if (INTERACTIVE_TAGS.has(el.tagName)) return true;
    const role = el.getAttribute("role");
    if (role && INTERACTIVE_ROLES.has(role)) return true;
    if (el.hasAttribute("contenteditable") &&
        el.getAttribute("contenteditable") !== "false") return true;
    if (el.hasAttribute("onclick")) return true;
    const tabindex = el.getAttribute("tabindex");
    if (tabindex !== null && tabindex !== "-1") return true;
    return false;
  };

  const cleanText = (s) => (s || "").replace(/\s+/g, " ").trim();

  const accessibleName = (el) => {
    const aria = el.getAttribute("aria-label");
    if (aria) return cleanText(aria);
    const labelledBy = el.getAttribute("aria-labelledby");
    if (labelledBy) {
      const ref = document.getElementById(labelledBy);
      if (ref) return cleanText(ref.innerText);
    }
    if (el.tagName === "INPUT" || el.tagName === "TEXTAREA") {
      const id = el.id;
      if (id) {
        const label = document.querySelector(`label[for="${CSS.escape(id)}"]`);
        if (label) return cleanText(label.innerText);
      }
      const wrapLabel = el.closest("label");
      if (wrapLabel) return cleanText(wrapLabel.innerText);
      if (el.placeholder) return cleanText(el.placeholder);
      if (el.name) return cleanText(el.name);
    }
    if (el.tagName === "IMG") return cleanText(el.alt || "");
    return cleanText(el.innerText || el.value || el.title || "");
  };

  const roleOf = (el) => {
    const r = el.getAttribute("role");
    if (r) return r;
    switch (el.tagName) {
      case "A": return el.href ? "link" : "generic";
      case "BUTTON": return "button";
      case "INPUT": {
        const t = (el.type || "text").toLowerCase();
        if (["button", "submit", "reset", "image"].includes(t)) return "button";
        if (t === "checkbox") return "checkbox";
        if (t === "radio") return "radio";
        if (t === "search") return "searchbox";
        return "textbox";
      }
      case "TEXTAREA": return "textbox";
      case "SELECT": return "combobox";
      case "LABEL": return "label";
      case "SUMMARY": return "button";
      case "OPTION": return "option";
      default: return "generic";
    }
  };

  // Find a "meaningful" container ancestor and return its compact text.
  // Strategy: walk up looking for an ancestor that (a) has a structural
  // role (article/li/section/[role=row|listitem|group]) OR (b) whose
  // visible text is substantially longer than the element's own text
  // (suggesting it's a card containing extra info). Then strip the
  // element's own text from the container's text and shorten.
  const STRUCTURAL = new Set(["ARTICLE", "LI", "SECTION", "TR", "FORM",
                              "FIELDSET", "DIALOG", "ASIDE"]);
  const STRUCTURAL_ROLES = new Set(["row", "listitem", "group", "article",
                                    "region", "dialog", "tabpanel", "card"]);

  const findContainer = (el) => {
    const ownText = cleanText(el.innerText || el.value || "");
    let cur = el.parentElement;
    let hops = 0;
    while (cur && hops < 8) {
      const role = cur.getAttribute && cur.getAttribute("role");
      if (STRUCTURAL.has(cur.tagName) ||
          (role && STRUCTURAL_ROLES.has(role))) {
        return cur;
      }
      const t = cleanText(cur.innerText || "");
      // Container heuristic — substantially more text than the element
      // alone, but not the whole document.
      if (t.length > ownText.length + 30 && t.length < 600) {
        return cur;
      }
      cur = cur.parentElement;
      hops++;
    }
    return null;
  };

  const containerContext = (el) => {
    const container = findContainer(el);
    if (!container) return "";
    let t = cleanText(container.innerText || "");
    const own = cleanText(el.innerText || el.value || "");
    if (own && t.includes(own)) {
      t = (t.slice(0, t.indexOf(own)) + " " + t.slice(t.indexOf(own) + own.length)).trim();
      t = t.replace(/\s+/g, " ");
    }
    if (!t) return "";
    return t.length > CONTEXT_LIMIT ? t.slice(0, CONTEXT_LIMIT) + "…" : t;
  };

  // Walk light + shadow DOM.
  const elements = [];
  const walk = (root) => {
    const stack = [root];
    while (stack.length) {
      const node = stack.pop();
      if (!node || node.nodeType !== 1) continue;
      if (isVisible(node) && isInteractive(node)) {
        elements.push(node);
        if (elements.length >= MAX_ELEMENTS) return;
      }
      if (node.shadowRoot) {
        for (const c of node.shadowRoot.children) stack.push(c);
      }
      for (let i = node.children.length - 1; i >= 0; i--) {
        stack.push(node.children[i]);
      }
    }
  };
  walk(document.body || document.documentElement);

  const out = [];
  elements.forEach((el, idx) => {
    const id = idx + 1;
    el.setAttribute("data-agent-id", String(id));
    const rect = el.getBoundingClientRect();
    let text = accessibleName(el);
    if (text.length > TEXT_LIMIT) text = text.slice(0, TEXT_LIMIT) + "…";
    const entry = {
      id,
      role: roleOf(el),
      text,
      x: Math.round(rect.x + rect.width / 2),
      y: Math.round(rect.y + rect.height / 2),
      w: Math.round(rect.width),
      h: Math.round(rect.height),
    };
    if (el.tagName === "INPUT" || el.tagName === "TEXTAREA") {
      entry.type = (el.type || "text").toLowerCase();
      if (entry.type !== "password") {
        const v = (el.value || "").toString();
        if (v) entry.value = v.length > TEXT_LIMIT ? v.slice(0, TEXT_LIMIT) + "…" : v;
      }
      if (el.placeholder) entry.placeholder = cleanText(el.placeholder);
    }
    if (el.tagName === "INPUT" &&
        (el.type === "checkbox" || el.type === "radio")) {
      entry.checked = !!el.checked;
    }
    if (el.tagName === "SELECT") {
      const sel = el.options[el.selectedIndex];
      if (sel) entry.value = cleanText(sel.text);
    }
    // href intentionally omitted — it inflates tokens without helping the agent.
    const ariaExpanded = el.getAttribute("aria-expanded");
    if (ariaExpanded !== null) entry.expanded = ariaExpanded === "true";

    const ariaSelected = el.getAttribute("aria-selected");
    if (ariaSelected !== null) {
      entry.selected = ariaSelected === "true";
    } else if (el.tagName === "OPTION" && el.selected) {
      entry.selected = true;
    }

    const ariaCurrent = el.getAttribute("aria-current");
    if (ariaCurrent !== null && ariaCurrent !== "false") entry.current = ariaCurrent;

    const isDisabled = el.disabled === true || el.getAttribute("aria-disabled") === "true"
      || el.hasAttribute("disabled");
    if (isDisabled) entry.disabled = true;

    const ariaChecked = el.getAttribute("aria-checked");
    if (ariaChecked !== null && entry.checked === undefined) {
      entry.checked = ariaChecked === "true";
    }

    // Context — collected for every element.
    const ctx = containerContext(el);
    if (ctx) entry.context = ctx;

    // Priority flag — only the element's OWN text, never ctx (ctx contains
    // nav-bar text that would match keywords on every element of the page).
    if (PRIORITY_RE.test(entry.text)) {
      entry.priority = true;
    }

    out.push(entry);
  });

  let pageText = "";
  try {
    pageText = cleanText(document.body.innerText || "");
    if (pageText.length > PAGE_TEXT_LIMIT) {
      pageText = pageText.slice(0, PAGE_TEXT_LIMIT) + "…[truncated]";
    }
  } catch (_) {}

  return {
    url: location.href,
    title: document.title,
    scroll: { x: window.scrollX, y: window.scrollY,
              maxY: Math.max(0, document.documentElement.scrollHeight - window.innerHeight) },
    viewport: { w: window.innerWidth, h: window.innerHeight },
    elements: out,
    text: pageText,
    truncated: elements.length >= MAX_ELEMENTS,
  };
})
