"""Tool schemas for the OpenAI Chat Completions API plus a dispatcher.

The dispatcher translates a `tool_call` into a call against `BrowserController`
(or the agent itself for `ask_user` / `complete`) and returns a string. Errors
are returned as plain strings prefixed with `ERROR:` so the model can reflect
and retry — the simplest form of the *reflection* pattern.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable

from .browser import BrowserController, Snapshot


# ---------------------------------------------------------------------------
# Tool schemas — OpenAI Chat Completions / OpenAI-compatible format.
# Each entry: {"type":"function", "function":{...}}
# ---------------------------------------------------------------------------
def _fn(name: str, description: str, properties: dict[str, Any],
        required: list[str] | None = None) -> dict[str, Any]:
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": {
                "type": "object",
                "properties": properties,
                "required": required or [],
                "additionalProperties": False,
            },
        },
    }


TOOLS: list[dict[str, Any]] = [
    _fn("snapshot",
        "Return a fresh snapshot of the current page: URL, title, and a "
        "numbered list of every visible interactive element with its role "
        "(button, link, textbox, ...) and accessible text. Also returns the "
        "visible page text. ALWAYS call this after any navigation or action "
        "that may change the page, before deciding what to do next.",
        properties={}),
    _fn("navigate",
        "Navigate the browser to an absolute URL.",
        properties={"url": {"type": "string", "description": "Full URL (https://...)."}},
        required=["url"]),
    _fn("click",
        "Click the interactive element with the given numeric id "
        "(from the latest snapshot).",
        properties={"element_id": {"type": "integer"}},
        required=["element_id"]),
    _fn("type_text",
        "Type text into the given element (textbox/searchbox). The field is "
        "cleared first unless clear=false. Set submit=true to press Enter "
        "after typing (useful for search boxes).",
        properties={
            "element_id": {"type": "integer"},
            "text": {"type": "string"},
            "submit": {"type": "boolean"},
            "clear": {"type": "boolean"},
        },
        required=["element_id", "text"]),
    _fn("press_key",
        "Press a keyboard key on the page (e.g. 'Enter', 'Escape', 'Tab', "
        "'ArrowDown', 'PageDown').",
        properties={"key": {"type": "string"}},
        required=["key"]),
    _fn("hover",
        "Hover the mouse over an element. Useful to reveal hover-triggered "
        "menus, tooltips, or quick-action buttons that only show on mouseover.",
        properties={"element_id": {"type": "integer"}},
        required=["element_id"]),
    _fn("select_option",
        "Pick an option in a native <select> dropdown (combobox). Pass the "
        "visible option label (or its value) as `value`. For custom non-"
        "native dropdowns, click the combobox to open it then click an "
        "option element from the resulting snapshot.",
        properties={
            "element_id": {"type": "integer"},
            "value": {"type": "string"},
        },
        required=["element_id", "value"]),
    _fn("scroll",
        "Scroll the current page up or down by N pixels (default 600).",
        properties={
            "direction": {"type": "string", "enum": ["up", "down"]},
            "amount": {"type": "integer"},
        },
        required=["direction"]),
    _fn("go_back", "Navigate one step back in browser history.", properties={}),
    _fn("go_forward", "Navigate one step forward in browser history.", properties={}),
    _fn("wait",
        "Pause for N seconds (0–10). Useful when a UI element is animating in.",
        properties={"seconds": {"type": "number"}},
        required=["seconds"]),
    _fn("read_page",
        "Return the FULL visible text of the current page, without the "
        "interactive elements list. Use this when you need to read a long "
        "piece of content (email body, vacancy description, article) that "
        "is truncated in the regular snapshot view. The text is what a "
        "human would see — headers, paragraphs, lists.",
        properties={}),
    _fn("list_tabs",
        "List all open browser tabs with their URL and title.",
        properties={}),
    _fn("switch_tab",
        "Switch the active tab by its index (from list_tabs).",
        properties={"index": {"type": "integer"}},
        required=["index"]),
    _fn("ask_user",
        "Ask the human user for additional information, a decision, or "
        "confirmation. Use only when you genuinely cannot proceed without "
        "input (ambiguous choice, missing data, or before an irreversible "
        "action like submitting a payment). The agent loop will pause until "
        "the user answers.",
        properties={"question": {"type": "string"}},
        required=["question"]),
    _fn("complete",
        "Signal that the task is fully done. Provide a concise summary. "
        "Calling this ends the session.",
        properties={"summary": {"type": "string"}},
        required=["summary"]),
]


@dataclass
class ToolOutcome:
    text: str
    is_error: bool = False
    # Sentinels — interpreted by the agent loop.
    stop: bool = False               # set when complete() called
    ask_user: str | None = None      # set when ask_user() called
    # Latest snapshot — used by the agent to compress older snapshots.
    snapshot: Snapshot | None = None


class ToolDispatcher:
    """Maps tool_call names to BrowserController actions."""

    def __init__(self, browser: BrowserController, max_result_chars: int = 8000,
                 mini_snapshot_chars: int = 2500) -> None:
        self.browser = browser
        self.max_result_chars = max_result_chars
        self.mini_snapshot_chars = mini_snapshot_chars
        self._handlers: dict[str, Callable[[dict[str, Any]], ToolOutcome]] = {
            "snapshot": self._snapshot,
            "navigate": self._navigate,
            "click": self._click,
            "type_text": self._type_text,
            "press_key": self._press_key,
            "hover": self._hover,
            "select_option": self._select_option,
            "scroll": self._scroll,
            "go_back": self._go_back,
            "go_forward": self._go_forward,
            "wait": self._wait,
            "read_page": self._read_page,
            "list_tabs": self._list_tabs,
            "switch_tab": self._switch_tab,
            "ask_user": self._ask_user,
            "complete": self._complete,
        }

    def dispatch(self, name: str, args: dict[str, Any]) -> ToolOutcome:
        handler = self._handlers.get(name)
        if handler is None:
            return ToolOutcome(text=f"ERROR: unknown tool: {name}", is_error=True)
        try:
            out = handler(args or {})
        except Exception as e:
            # СОБЫТИЙНАЯ МОДЕЛЬ: При любой ошибке (особенно "Element no longer exists")
            # мы автоматически делаем свежий снимок и отдаем его вместе с ошибкой.
            # Это мгновенно синхронизирует агента с реальностью.
            try:
                snap = self.browser.snapshot()
                err_text = (
                    f"ERROR: {type(e).__name__}: {e}\n\n"
                    f"!!! PAGE STATE CHANGED. USE THESE NEW IDs:\n"
                    f"{snap.render(self.mini_snapshot_chars)}"
                )
                out = ToolOutcome(text=err_text, is_error=True, snapshot=snap)
            except Exception:
                out = ToolOutcome(text=f"ERROR: {type(e).__name__}: {e}", is_error=True)

        if len(out.text) > self.max_result_chars:
            out.text = out.text[: self.max_result_chars - 40] + "\n…[result truncated]"
        return out

    def _read_page(self, _: dict[str, Any]) -> ToolOutcome:
        # Return page text + a mini snapshot so the agent retains fresh IDs
        # after reading long content.
        text_content = self.browser.read_page()
        snap = self.browser.snapshot()
        mini = snap.render(self.mini_snapshot_chars)
        combined_text = f"{text_content}\n\n--- INTERACTIVE ELEMENTS (current IDs) ---\n{mini}"
        return ToolOutcome(text=combined_text, snapshot=snap)

    # ---- individual handlers --------------------------------------------
    def _snapshot(self, _: dict[str, Any]) -> ToolOutcome:
        snap = self.browser.snapshot()
        return ToolOutcome(text=snap.render(self.max_result_chars), snapshot=snap)

    def _with_snapshot(self, prefix: str) -> ToolOutcome:
        snap = self.browser.snapshot()
        return ToolOutcome(text=f"{prefix}\n\n{snap.render(self.max_result_chars)}",
                           snapshot=snap)

    def _navigate(self, a: dict[str, Any]) -> ToolOutcome:
        return self._with_snapshot(self.browser.navigate(a["url"]))

    @staticmethod
    def _eid(a: dict[str, Any], tool_name: str = "this tool") -> int | None:
        """Extract element_id, accepting 'index' as a fallback alias.

        Returns the integer id, or None if neither key is present (caller
        should return an error ToolOutcome in that case).
        """
        raw = a.get("element_id") if a.get("element_id") is not None else a.get("index")
        if raw is None:
            return None
        return int(raw)

    def _click(self, a: dict[str, Any]) -> ToolOutcome:
        eid = self._eid(a, "click")
        if eid is None:
            return ToolOutcome(
                text="ERROR: click() requires element_id (integer from INTERACTIVE ELEMENTS). Example: click(element_id=5)",
                is_error=True,
            )
        return self._with_snapshot(self.browser.click(eid))

    def _type_text(self, a: dict[str, Any]) -> ToolOutcome:
        eid = self._eid(a, "type_text")
        if eid is None:
            return ToolOutcome(
                text="ERROR: type_text() requires element_id (integer from INTERACTIVE ELEMENTS). Example: type_text(element_id=7, text='hello')",
                is_error=True,
            )
        msg = self.browser.type_text(
            element_id=eid,
            text=str(a["text"]),
            submit=bool(a.get("submit", False)),
            clear=bool(a.get("clear", True)),
        )
        return self._with_snapshot(msg)

    def _press_key(self, a: dict[str, Any]) -> ToolOutcome:
        return self._with_snapshot(self.browser.press_key(str(a["key"])))

    def _hover(self, a: dict[str, Any]) -> ToolOutcome:
        eid = self._eid(a, "hover")
        if eid is None:
            return ToolOutcome(
                text="ERROR: hover() requires element_id (integer from INTERACTIVE ELEMENTS). Example: hover(element_id=3)",
                is_error=True,
            )
        return self._with_snapshot(self.browser.hover(eid))

    def _select_option(self, a: dict[str, Any]) -> ToolOutcome:
        eid = self._eid(a, "select_option")
        if eid is None:
            return ToolOutcome(
                text="ERROR: select_option() requires element_id (integer from INTERACTIVE ELEMENTS).",
                is_error=True,
            )
        return self._with_snapshot(self.browser.select_option(eid, str(a["value"])))

    def _scroll(self, a: dict[str, Any]) -> ToolOutcome:
        msg = self.browser.scroll(str(a.get("direction", "down")),
                                  int(a.get("amount", 600)))
        return self._with_snapshot(msg)

    def _go_back(self, _: dict[str, Any]) -> ToolOutcome:
        return self._with_snapshot(self.browser.go_back())

    def _go_forward(self, _: dict[str, Any]) -> ToolOutcome:
        return self._with_snapshot(self.browser.go_forward())

    def _wait(self, a: dict[str, Any]) -> ToolOutcome:
        return ToolOutcome(text=self.browser.wait(float(a["seconds"])))


    def _list_tabs(self, _: dict[str, Any]) -> ToolOutcome:
        tabs = self.browser.list_tabs()
        if not tabs:
            return ToolOutcome(text="No tabs.")
        lines = [
            f"[{t['index']}] {'*' if t['active'] else ' '} {t['title']!r} — {t['url']}"
            for t in tabs
        ]
        return ToolOutcome(text="\n".join(lines))

    def _switch_tab(self, a: dict[str, Any]) -> ToolOutcome:
        return self._with_snapshot(self.browser.switch_tab(int(a["index"])))

    def _ask_user(self, a: dict[str, Any]) -> ToolOutcome:
        q = str(a["question"]).strip()
        return ToolOutcome(text="<awaiting user answer>", ask_user=q)

    def _complete(self, a: dict[str, Any]) -> ToolOutcome:
        return ToolOutcome(text=f"Task complete: {a.get('summary','')}", stop=True)
