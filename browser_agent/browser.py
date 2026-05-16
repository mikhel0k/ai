"""
Playwright browser wrapper with smart element interaction.
Supports multiple click strategies: by index, text, selector, or coordinates.
"""

import asyncio
import base64
import json
from typing import Optional, List, Dict, Any

from playwright.async_api import async_playwright, Page, Browser, BrowserContext


class BrowserManager:
    def __init__(self):
        self.playwright = None
        self.browser: Optional[Browser] = None
        self.context: Optional[BrowserContext] = None
        self.page: Optional[Page] = None
        # Stores elements from the last get_page_content call for index-based access
        self._elements: List[Dict] = []

    async def start(self, headless: bool = False):
        self.playwright = await async_playwright().start()
        self.browser = await self.playwright.chromium.launch(
            headless=headless,
            args=["--no-sandbox", "--disable-setuid-sandbox", "--disable-blink-features=AutomationControlled"],
        )
        self.context = await self.browser.new_context(
            viewport={"width": 1280, "height": 800},
            user_agent=(
                "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/120.0.0.0 Safari/537.36"
            ),
        )
        self.page = await self.context.new_page()
        await self.page.goto("about:blank")

    # ─── Navigation ────────────────────────────────────────────────────────────

    async def navigate(self, url: str) -> str:
        try:
            if not url.startswith(("http://", "https://")):
                url = "https://" + url
            await self.page.goto(url, wait_until="domcontentloaded", timeout=30_000)
            try:
                await self.page.wait_for_load_state("networkidle", timeout=5_000)
            except Exception:
                pass
            return f"Navigated to {self.page.url}"
        except Exception as e:
            return f"Navigation error: {e}"

    async def go_back(self) -> str:
        try:
            await self.page.go_back(wait_until="domcontentloaded", timeout=10_000)
            return f"Went back to {self.page.url}"
        except Exception as e:
            return f"Back error: {e}"

    async def go_forward(self) -> str:
        try:
            await self.page.go_forward(wait_until="domcontentloaded", timeout=10_000)
            return f"Went forward to {self.page.url}"
        except Exception as e:
            return f"Forward error: {e}"

    # ─── Observation ───────────────────────────────────────────────────────────

    async def screenshot(self) -> str:
        """Returns base64-encoded PNG screenshot."""
        try:
            data = await self.page.screenshot(type="png")
            return base64.b64encode(data).decode("utf-8")
        except Exception as e:
            return f"error:{e}"

    async def get_page_content(self) -> str:
        """
        Returns simplified DOM: indexed interactive elements + page text.
        Element indices are valid for the next click/type call.
        """
        try:
            raw = await self.page.evaluate("""
            () => {
                const TAG_SELECTOR = [
                    'a', 'button', 'input', 'textarea', 'select',
                    '[role="button"]', '[role="link"]', '[role="tab"]',
                    '[role="menuitem"]', '[role="option"]',
                    '[role="checkbox"]', '[role="radio"]',
                    '[role="combobox"]', '[role="listbox"]',
                    '[contenteditable="true"]',
                    '[tabindex]:not([tabindex="-1"])'
                ].join(', ');

                const nodes = document.querySelectorAll(TAG_SELECTOR);
                const elements = [];

                nodes.forEach(el => {
                    const r = el.getBoundingClientRect();
                    const style = window.getComputedStyle(el);
                    const visible = (
                        r.width > 0 && r.height > 0 &&
                        r.top < window.innerHeight && r.bottom > 0 &&
                        style.visibility !== 'hidden' &&
                        style.display !== 'none' &&
                        style.opacity !== '0'
                    );
                    if (!visible) return;

                    const text  = (el.textContent || '').trim().slice(0, 120);
                    const label = el.getAttribute('aria-label') || '';
                    const placeholder = el.placeholder || '';
                    const value = el.value || '';
                    const href  = el.href ? el.href.slice(0, 80) : '';
                    const desc  = (text || label || placeholder || value || href).slice(0, 80);

                    elements.push({
                        idx:         elements.length,
                        tag:         el.tagName.toLowerCase(),
                        type:        el.type  || '',
                        text:        text,
                        value:       value,
                        placeholder: placeholder,
                        label:       label,
                        href:        href,
                        role:        el.getAttribute('role') || '',
                        desc:        desc,
                        // center coordinates for mouse clicks
                        x: Math.round(r.left + r.width  / 2),
                        y: Math.round(r.top  + r.height / 2),
                    });
                });

                return {
                    title:    document.title,
                    url:      window.location.href,
                    elements: elements.slice(0, 80),
                    bodyText: (document.body.innerText || '').slice(0, 3000),
                };
            }
            """)

            self._elements = raw["elements"]

            lines = [
                f"URL:   {raw['url']}",
                f"Title: {raw['title']}",
                "",
                "=== INTERACTIVE ELEMENTS (use index to click/type) ===",
            ]
            for el in raw["elements"]:
                meta = el["tag"]
                if el["type"]:
                    meta += f"[{el['type']}]"
                if el["role"]:
                    meta += f"[role={el['role']}]"
                lines.append(f"[{el['idx']:2d}] <{meta}> \"{el['desc']}\"  @({el['x']},{el['y']})")

            lines += ["", "=== PAGE TEXT ===", raw["bodyText"]]
            return "\n".join(lines)

        except Exception as e:
            return f"Error getting page content: {e}"

    # ─── Interaction ───────────────────────────────────────────────────────────

    async def click(
        self,
        index: Optional[int] = None,
        text: Optional[str] = None,
        selector: Optional[str] = None,
        x: Optional[float] = None,
        y: Optional[float] = None,
    ) -> str:
        try:
            if index is not None:
                if 0 <= index < len(self._elements):
                    el = self._elements[index]
                    await self.page.mouse.click(el["x"], el["y"])
                    await self._wait_for_settle()
                    return f"Clicked [{index}] <{el['tag']}> \"{el['desc']}\" at ({el['x']},{el['y']})"
                return f"Index {index} out of range (0–{len(self._elements)-1})"

            if x is not None and y is not None:
                await self.page.mouse.click(float(x), float(y))
                await self._wait_for_settle()
                return f"Clicked at ({x}, {y})"

            if selector:
                await self.page.click(selector, timeout=5_000)
                await self._wait_for_settle()
                return f"Clicked selector '{selector}'"

            if text:
                for fn in [
                    lambda: self.page.get_by_text(text, exact=True).first.click(timeout=3_000),
                    lambda: self.page.get_by_text(text).first.click(timeout=3_000),
                    lambda: self.page.get_by_role("button", name=text).click(timeout=3_000),
                    lambda: self.page.get_by_role("link",   name=text).click(timeout=3_000),
                    lambda: self.page.click(f"text={text}", timeout=3_000),
                ]:
                    try:
                        await fn()
                        await self._wait_for_settle()
                        return f"Clicked element with text '{text}'"
                    except Exception:
                        continue
                return f"Could not find element with text '{text}'"

            return "No click target specified (provide index, text, selector, or x/y)"

        except Exception as e:
            return f"Click error: {e}"

    async def type_text(
        self,
        text: str,
        index: Optional[int] = None,
        selector: Optional[str] = None,
        clear_first: bool = True,
    ) -> str:
        try:
            if index is not None and 0 <= index < len(self._elements):
                el = self._elements[index]
                await self.page.mouse.click(el["x"], el["y"])
                if clear_first:
                    await self.page.keyboard.press("Control+a")
                    await self.page.keyboard.press("Delete")
                await self.page.keyboard.type(text, delay=40)
                return f"Typed into [{index}] \"{el['desc']}\": '{text[:60]}'"

            if selector:
                if clear_first:
                    await self.page.fill(selector, text)
                else:
                    await self.page.type(selector, text, delay=40)
                return f"Typed into '{selector}': '{text[:60]}'"

            # Type into focused element
            if clear_first:
                await self.page.keyboard.press("Control+a")
                await self.page.keyboard.press("Delete")
            await self.page.keyboard.type(text, delay=40)
            return f"Typed text: '{text[:60]}'"

        except Exception as e:
            return f"Type error: {e}"

    async def press_key(self, key: str) -> str:
        try:
            await self.page.keyboard.press(key)
            return f"Pressed '{key}'"
        except Exception as e:
            return f"Key error: {e}"

    async def scroll(self, direction: str = "down", amount: int = 500) -> str:
        try:
            dx, dy = 0, 0
            if direction == "down":
                dy = amount
            elif direction == "up":
                dy = -amount
            elif direction == "right":
                dx = amount
            elif direction == "left":
                dx = -amount
            await self.page.evaluate(f"window.scrollBy({dx}, {dy})")
            await asyncio.sleep(0.3)
            return f"Scrolled {direction} {amount}px"
        except Exception as e:
            return f"Scroll error: {e}"

    async def hover(
        self,
        index: Optional[int] = None,
        x: Optional[float] = None,
        y: Optional[float] = None,
        selector: Optional[str] = None,
    ) -> str:
        try:
            if index is not None and 0 <= index < len(self._elements):
                el = self._elements[index]
                await self.page.mouse.move(el["x"], el["y"])
                await asyncio.sleep(0.5)
                return f"Hovered over [{index}] \"{el['desc']}\""
            if x is not None and y is not None:
                await self.page.mouse.move(float(x), float(y))
                await asyncio.sleep(0.5)
                return f"Hovered at ({x}, {y})"
            if selector:
                await self.page.hover(selector)
                return f"Hovered over '{selector}'"
            return "No hover target specified"
        except Exception as e:
            return f"Hover error: {e}"

    async def select_option(
        self,
        index: Optional[int] = None,
        selector: Optional[str] = None,
        value: Optional[str] = None,
        label: Optional[str] = None,
    ) -> str:
        try:
            target = selector
            if index is not None and 0 <= index < len(self._elements):
                el = self._elements[index]
                # Click to open the select, then use keyboard
                await self.page.mouse.click(el["x"], el["y"])
                await asyncio.sleep(0.3)
                if label:
                    # Type to filter then press Enter
                    await self.page.keyboard.type(label)
                    await asyncio.sleep(0.2)
                    await self.page.keyboard.press("Enter")
                    return f"Selected '{label}' in [{index}]"
                return f"Opened select [{index}]"

            if target:
                if value:
                    await self.page.select_option(target, value=value)
                elif label:
                    await self.page.select_option(target, label=label)
                return f"Selected option in '{target}'"

            return "No select target specified"
        except Exception as e:
            return f"Select error: {e}"

    async def wait(self, seconds: float = 2.0) -> str:
        await asyncio.sleep(seconds)
        return f"Waited {seconds}s"

    async def execute_js(self, script: str) -> str:
        try:
            result = await self.page.evaluate(script)
            if result is None:
                return "JS executed (no return value)"
            return f"JS result: {json.dumps(result, ensure_ascii=False)[:600]}"
        except Exception as e:
            return f"JS error: {e}"

    async def get_url(self) -> str:
        return self.page.url if self.page else "no page"

    # ─── Internal helpers ──────────────────────────────────────────────────────

    async def _wait_for_settle(self, timeout: int = 3_000):
        """Brief wait for DOM to settle after an interaction."""
        try:
            await self.page.wait_for_load_state("domcontentloaded", timeout=timeout)
        except Exception:
            await asyncio.sleep(0.3)

    async def close(self):
        try:
            if self.browser:
                await self.browser.close()
            if self.playwright:
                await self.playwright.stop()
        except Exception:
            pass
