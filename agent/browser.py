"""Playwright wrapper exposing a small, agent-friendly API.

The agent does NOT see selectors. It works with numeric element IDs that we
generate by injecting `page_snapshot.js` into every page. Each interactive,
visible element is tagged with `data-agent-id="N"` and the snapshot returns
the list. Agent actions (`click`, `type_text`, ...) accept that ID and we
resolve it back to a Playwright Locator.
"""
from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from playwright.sync_api import (
    Browser,
    BrowserContext,
    Error as PlaywrightError,
    Page,
    TimeoutError as PlaywrightTimeoutError,
    sync_playwright,
)

SNAPSHOT_JS = (Path(__file__).parent / "page_snapshot.js").read_text(encoding="utf-8")


def _sanitize(obj: Any) -> Any:
    """Recursively strip lone surrogate characters from all strings.

    JavaScript (and therefore Playwright) uses UTF-16 internally.  Pages can
    return strings that contain lone surrogates (e.g. \\udcd0) which are legal
    in Python's internal representation but crash UTF-8 serialisation when we
    send them to the model API.  Replacing them with the Unicode replacement
    character (U+FFFD) is safe — the text is still readable.
    """
    if isinstance(obj, str):
        return obj.encode("utf-8", errors="replace").decode("utf-8")
    if isinstance(obj, dict):
        return {k: _sanitize(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_sanitize(v) for v in obj]
    return obj


@dataclass
class Snapshot:
    url: str
    title: str
    elements: list[dict[str, Any]]
    text: str
    scroll: dict[str, int]
    viewport: dict[str, int]
    truncated: bool = False

    def render(self, max_chars: int = 8000) -> str:
        """Render snapshot as compact text for the model."""
        lines: list[str] = []
        lines.append(f"URL: {self.url}")
        lines.append(f"TITLE: {self.title}")
        lines.append(
            f"SCROLL: y={self.scroll.get('y',0)} of {self.scroll.get('maxY',0)} "
            f"(viewport {self.viewport.get('w',0)}x{self.viewport.get('h',0)})"
        )
        lines.append("")
        lines.append(f"INTERACTIVE ELEMENTS ({len(self.elements)}"
                     f"{', truncated' if self.truncated else ''}):")
        for e in self.elements:
            bits = [f"[{e['id']}]", e.get("role", "?")]

            priority = bool(e.get("priority"))

            # Element text.  Priority elements are never truncated; others cap at 40 chars.
            raw_text = e.get("text") or ""
            display_text = raw_text if priority else (
                raw_text if len(raw_text) <= 40 else raw_text[:40] + "…"
            )
            if display_text:
                bits.append(json.dumps(display_text, ensure_ascii=False))

            extras = []
            if e.get("placeholder") and not raw_text:
                extras.append(f"placeholder={json.dumps(e['placeholder'], ensure_ascii=False)}")
            if "value" in e:
                v = str(e["value"])
                if not priority and len(v) > 40:
                    v = v[:40] + "…"
                extras.append(f"value={json.dumps(v, ensure_ascii=False)}")
            if e.get("checked") is not None:
                extras.append(f"checked={e['checked']}")
            if e.get("selected") is not None:
                extras.append(f"selected={e['selected']}")
            if e.get("expanded") is not None:
                extras.append(f"expanded={e['expanded']}")
            if e.get("disabled"):
                extras.append("disabled=true")
            if e.get("current"):
                extras.append(f"current={e['current']}")
            # Context: always shown for priority elements; otherwise only when
            # the element itself has no readable text (icon-only buttons etc.).
            ctx_val = e.get("context") or ""
            if ctx_val and (priority or not raw_text):
                if not priority and len(ctx_val) > 60:
                    ctx_val = ctx_val[:60] + "…"
                extras.append(f"ctx={json.dumps(ctx_val, ensure_ascii=False)}")

            if extras:
                bits.append("(" + ", ".join(extras) + ")")
            lines.append("  " + " ".join(bits))

        lines.append("")
        if self.text:
            lines.append("PAGE TEXT:")
            lines.append(self.text)
        out = "\n".join(lines)
        if len(out) > max_chars:
            out = out[: max_chars - 40] + "\n…[snapshot truncated for context]"
        return out


class BrowserController:
    """Owns a Playwright instance and the single active page."""

    def __init__(self, profile_dir: Path, headless: bool = False,
                 channel: str = "chrome") -> None:
        self.profile_dir = profile_dir
        self.headless = headless
        self.channel = channel
        self._pw = None
        self._context: Optional[BrowserContext] = None
        self._page: Optional[Page] = None

    # ---- lifecycle -------------------------------------------------------
    def start(self) -> None:
        self.profile_dir.mkdir(parents=True, exist_ok=True)
        self._pw = sync_playwright().start()
        launch_kwargs: dict[str, Any] = dict(
            user_data_dir=str(self.profile_dir),
            headless=self.headless,
            viewport={"width": 1280, "height": 800},
            args=[
                "--disable-blink-features=AutomationControlled",
                "--disable-infobars",
            ],
        )
        if self.channel:
            launch_kwargs["channel"] = self.channel
        # Persistent context = persistent login cookies.
        self._context = self._pw.chromium.launch_persistent_context(**launch_kwargs)
        # Light stealth — hide the webdriver flag on every new document.
        self._context.add_init_script(
            "Object.defineProperty(navigator, 'webdriver', {get: () => undefined})"
        )
        if self._context.pages:
            self._page = self._context.pages[0]
        else:
            self._page = self._context.new_page()
        # Auto-track popup/new pages so the agent's "current page" follows
        # the user's intuition: most recently focused tab.
        self._context.on("page", self._on_new_page)
        self._page.set_default_timeout(15000)

    def _on_new_page(self, page: Page) -> None:
        self._page = page
        try:
            page.set_default_timeout(15000)
        except Exception:
            pass

    def close(self) -> None:
        # The user may have closed the browser window manually, leaving us
        # with a dead driver connection. Swallow any teardown errors.
        try:
            if self._context:
                self._context.close()
        except Exception:
            pass
        try:
            if self._pw:
                self._pw.stop()
        except Exception:
            pass
        self._context = None
        self._page = None
        self._pw = None

    # ---- helpers ---------------------------------------------------------
    @property
    def page(self) -> Page:
        if not self._page:
            raise RuntimeError("Browser not started")
        # Prefer most recent non-closed page.
        if self._context:
            live = [p for p in self._context.pages if not p.is_closed()]
            if live:
                self._page = live[-1]
        return self._page

    def _wait_settled(self, timeout_ms: int = 5000) -> None:
        try:
            self.page.wait_for_load_state("domcontentloaded", timeout=timeout_ms)
        except PlaywrightTimeoutError:
            pass
        # short network idle wait — many SPAs need it
        try:
            self.page.wait_for_load_state("networkidle", timeout=2000)
        except PlaywrightTimeoutError:
            pass

    def _locator(self, element_id: int):
        return self.page.locator(f"[data-agent-id='{int(element_id)}']").first

    def _element_exists(self, element_id: int) -> bool:
        try:
            return self._locator(element_id).count() > 0
        except PlaywrightError:
            return False

    def _describe_element(self, element_id: int) -> dict[str, Any]:
        """Return tag/role/editability info for the element with the given id."""
        try:
            return self.page.evaluate(
                "id => {"
                " const el = document.querySelector(`[data-agent-id='${id}']`);"
                " if (!el) return null;"
                " return {"
                "   tag: el.tagName,"
                "   role: el.getAttribute('role') || '',"
                "   type: (el.getAttribute('type') || '').toLowerCase(),"
                "   editable: el.isContentEditable || false,"
                "   text: (el.innerText || el.value || '').slice(0, 80),"
                " };"
                "}",
                int(element_id),
            ) or {}
        except PlaywrightError:
            return {}

    @staticmethod
    def _is_typeable(info: dict[str, Any]) -> bool:
        tag = (info.get("tag") or "").upper()
        if tag == "TEXTAREA":
            return True
        if tag == "INPUT":
            t = info.get("type") or "text"
            # Anything that takes text input.
            return t not in ("button", "submit", "reset", "checkbox",
                             "radio", "file", "image", "hidden", "range",
                             "color")
        if info.get("editable"):
            return True
        role = (info.get("role") or "").lower()
        return role in ("textbox", "searchbox", "combobox")

    def _js_click(self, element_id: int) -> bool:
        """Last-resort click via JS — bypasses visibility/scroll checks."""
        try:
            ok = self.page.evaluate(
                "id => {"
                " const el = document.querySelector(`[data-agent-id='${id}']`);"
                " if (!el) return false;"
                " el.scrollIntoView({block:'center', inline:'center'});"
                " el.click();"
                " return true;"
                "}",
                int(element_id),
            )
            return bool(ok)
        except PlaywrightError:
            return False

    # ---- agent-facing actions -------------------------------------------

    def snapshot(self, max_elements: int = 200) -> Snapshot:
        self._wait_settled()
        # Brief pause so modal/calendar animations finish before freezing the DOM.
        try:
            self.page.wait_for_timeout(400)
        except PlaywrightError:
            pass
        try:
            data = _sanitize(self.page.evaluate(SNAPSHOT_JS, {"maxElements": max_elements}))
        except PlaywrightError as e:
            raise RuntimeError(f"Failed to snapshot: {e}")

        return Snapshot(
            url=data["url"],
            title=data["title"],
            elements=data["elements"],
            text=data.get("text", ""),
            scroll=data.get("scroll", {}),
            viewport=data.get("viewport", {}),
            truncated=data.get("truncated", False),
        )

    def get_visual_context(self):
        """Метод для передачи скриншота в мультимодальную модель"""
        return self.page.screenshot(type="jpeg", quality=50).hex()

    def navigate(self, url: str) -> str:
        if not url.startswith(("http://", "https://")):
            url = "https://" + url
        self.page.goto(url, wait_until="domcontentloaded", timeout=30000)
        self._wait_settled()
        return f"Loaded {self.page.url}"

    def click(self, element_id: int) -> str:
        if not self._element_exists(element_id):
            raise RuntimeError(
                f"Element {element_id} no longer exists on the page. "
                "Call snapshot() to get fresh element ids."
            )
        loc = self._locator(element_id)
        # Try the "nice" path first.
        try:
            loc.scroll_into_view_if_needed(timeout=3000)
        except PlaywrightTimeoutError:
            pass
        try:
            loc.click(timeout=5000)
        except (PlaywrightTimeoutError, PlaywrightError) as e:
            # Fallback: JS click — bypasses Playwright's visibility model
            # (some sites have CSS that confuses it, or the element is in a
            # transformed container).
            if self._js_click(element_id):
                self._wait_settled()
                return f"Clicked element {element_id} (via JS fallback)"
            raise RuntimeError(
                f"Could not click element {element_id}: {e}. "
                "The element may be obscured or off-screen — try scrolling "
                "or call snapshot() to get fresh ids."
            ) from e
        self._wait_settled()
        return f"Clicked element {element_id}"

    def type_text(self, element_id: int, text: str, submit: bool = False,
                  clear: bool = True) -> str:
        if not self._element_exists(element_id):
            raise RuntimeError(
                f"Element {element_id} no longer exists on the page. "
                "Call snapshot() to get fresh element ids."
            )
        info = self._describe_element(element_id)
        if not self._is_typeable(info):
            raise RuntimeError(
                f"Element {element_id} is not a text input "
                f"(tag={info.get('tag')!r}, role={info.get('role')!r}, "
                f"text={info.get('text','')[:60]!r}). type_text only works "
                "on <input>, <textarea>, contenteditable, or role=textbox/"
                "searchbox/combobox. Call snapshot() to find the right "
                "input field, then retry."
            )
        loc = self._locator(element_id)
        try:
            loc.scroll_into_view_if_needed(timeout=3000)
        except PlaywrightTimeoutError:
            pass
        # Focus the field so subsequent typing lands there.
        try:
            loc.click(timeout=3000)
        except PlaywrightError:
            self._js_click(element_id)
        # Try fill (cleanest for <input>/<textarea>), then keyboard fallback.
        used_fill = False
        if clear:
            try:
                loc.fill(text, timeout=5000)
                used_fill = True
            except PlaywrightError:
                pass
        if not used_fill:
            if clear:
                self.page.keyboard.press("Control+A")
                self.page.keyboard.press("Delete")
            self.page.keyboard.type(text, delay=15)
        if submit:
            self.page.keyboard.press("Enter")
            self._wait_settled()
            return f"Typed into {element_id} and submitted"
        return f"Typed into {element_id}"

    def press_key(self, key: str) -> str:
        self.page.keyboard.press(key)
        self._wait_settled()
        return f"Pressed {key}"

    def hover(self, element_id: int) -> str:
        if not self._element_exists(element_id):
            raise RuntimeError(
                f"Element {element_id} no longer exists on the page. "
                "Call snapshot() to get fresh element ids."
            )
        loc = self._locator(element_id)
        try:
            loc.scroll_into_view_if_needed(timeout=3000)
        except PlaywrightTimeoutError:
            pass
        try:
            loc.hover(timeout=5000)
        except PlaywrightError as e:
            raise RuntimeError(f"Could not hover element {element_id}: {e}") from e
        self._wait_settled()
        return f"Hovered element {element_id}"

    def select_option(self, element_id: int, value: str) -> str:
        if not self._element_exists(element_id):
            raise RuntimeError(
                f"Element {element_id} no longer exists on the page. "
                "Call snapshot() to get fresh element ids."
            )
        info = self._describe_element(element_id)
        tag = (info.get("tag") or "").upper()
        if tag != "SELECT":
            raise RuntimeError(
                f"Element {element_id} is not a <select> (tag={info.get('tag')!r}). "
                "Use click + then click an option from the dropdown, or "
                "type_text for a combobox/autocomplete input."
            )
        loc = self._locator(element_id)
        try:
            # Playwright accepts label OR value — try label first, fall
            # back to value match. Model usually says the visible label.
            loc.select_option(label=value, timeout=5000)
        except PlaywrightError:
            try:
                loc.select_option(value=value, timeout=5000)
            except PlaywrightError as e:
                raise RuntimeError(
                    f"Could not select {value!r} in element {element_id}: {e}"
                ) from e
        self._wait_settled()
        return f"Selected {value!r} in element {element_id}"

    def scroll(self, direction: str = "down", amount: int = 600) -> str:
        dy = amount if direction == "down" else -amount
        self.page.mouse.wheel(0, dy)
        time.sleep(0.3)
        return f"Scrolled {direction} by {amount}px"

    def go_back(self) -> str:
        self.page.go_back(wait_until="domcontentloaded")
        self._wait_settled()
        return "Navigated back"

    def go_forward(self) -> str:
        self.page.go_forward(wait_until="domcontentloaded")
        self._wait_settled()
        return "Navigated forward"

    def wait(self, seconds: float) -> str:
        seconds = max(0.0, min(seconds, 10.0))
        time.sleep(seconds)
        return f"Waited {seconds:.1f}s"

    def list_tabs(self) -> list[dict[str, Any]]:
        if not self._context:
            return []
        out = []
        for i, p in enumerate(self._context.pages):
            if p.is_closed():
                continue
            out.append({"index": i, "url": p.url, "title": p.title(),
                        "active": p is self._page})
        return out

    def switch_tab(self, index: int) -> str:
        if not self._context:
            raise RuntimeError("No context")
        pages = [p for p in self._context.pages if not p.is_closed()]
        if index < 0 or index >= len(pages):
            raise RuntimeError(f"No tab at index {index}; have {len(pages)}")
        self._page = pages[index]
        self._page.bring_to_front()
        return f"Switched to tab {index}: {self._page.url}"

    def screenshot(self, path: Path) -> str:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.page.screenshot(path=str(path), full_page=False)
        return str(path)

    def read_page(self, max_chars: int = 16000) -> str:
        """Return the page's visible text without the noisy interactive
        list — useful when the agent needs to read a long article, email,
        or vacancy description that gets truncated in the snapshot view.
        """
        self._wait_settled()
        try:
            text = _sanitize(self.page.evaluate(
                "() => (document.body && document.body.innerText) || ''"
            ))
        except PlaywrightError as e:
            raise RuntimeError(f"Could not read page text: {e}") from e
        text = "\n".join(line.strip() for line in (text or "").splitlines()
                        if line.strip())
        url = self.page.url
        title = self.page.title()
        scroll = self.page.evaluate(
            "() => ({y: window.scrollY, "
            "maxY: Math.max(0, document.documentElement.scrollHeight - window.innerHeight)})"
        )
        header = (f"URL: {url}\nTITLE: {title}\n"
                  f"SCROLL: y={scroll['y']} of {scroll['maxY']}\n\n")
        body = text
        if len(body) > max_chars:
            body = body[: max_chars - 40] + "\n…[truncated — scroll and read again]"
        return header + body
