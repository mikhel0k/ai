"""
Tool schemas for Claude API + execution dispatcher.
Each tool maps directly to a BrowserManager method or an agent control signal.
"""

from __future__ import annotations

import json
from typing import Any, Callable, Coroutine, Dict, Optional

from browser import BrowserManager

# ─── Tool schemas ──────────────────────────────────────────────────────────────

TOOLS = [
    {
        "name": "think",
        "description": (
            "Reason through the situation before acting. "
            "Use this to plan, analyze the current page, or figure out next steps. "
            "Your thoughts are private — not shown to the user."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "thought": {"type": "string", "description": "Your reasoning"}
            },
            "required": ["thought"],
        },
    },
    {
        "name": "screenshot",
        "description": (
            "Take a screenshot of the current browser viewport. "
            "Use this to see what is currently on the page."
        ),
        "input_schema": {"type": "object", "properties": {}},
    },
    {
        "name": "get_page_content",
        "description": (
            "Get a structured list of all visible interactive elements on the page "
            "(links, buttons, inputs, etc.) with their index numbers, text, and positions. "
            "Also returns the page text. Use element indices for precise clicking/typing."
        ),
        "input_schema": {"type": "object", "properties": {}},
    },
    {
        "name": "navigate",
        "description": "Navigate the browser to a URL.",
        "input_schema": {
            "type": "object",
            "properties": {
                "url": {"type": "string", "description": "Full URL (e.g. 'https://google.com')"}
            },
            "required": ["url"],
        },
    },
    {
        "name": "click",
        "description": (
            "Click an element. Choose ONE targeting method:\n"
            "- index: element index from get_page_content (most reliable)\n"
            "- text: visible text of the element\n"
            "- selector: CSS selector\n"
            "- x + y: pixel coordinates (use when reading positions from screenshot)"
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "index":    {"type": "integer", "description": "Element index from get_page_content"},
                "text":     {"type": "string",  "description": "Visible text of the element"},
                "selector": {"type": "string",  "description": "CSS selector"},
                "x":        {"type": "number",  "description": "X coordinate"},
                "y":        {"type": "number",  "description": "Y coordinate"},
            },
        },
    },
    {
        "name": "type_text",
        "description": (
            "Type text into an input field. "
            "Optionally target by index (from get_page_content) or CSS selector. "
            "By default clears the field first."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "text":        {"type": "string",  "description": "Text to type"},
                "index":       {"type": "integer", "description": "Element index from get_page_content"},
                "selector":    {"type": "string",  "description": "CSS selector for the input"},
                "clear_first": {"type": "boolean", "description": "Clear field before typing (default true)"},
            },
            "required": ["text"],
        },
    },
    {
        "name": "press_key",
        "description": (
            "Press a keyboard key. "
            "Examples: 'Enter', 'Tab', 'Escape', 'ArrowDown', 'ArrowUp', "
            "'Control+a', 'Control+c', 'Backspace', 'Delete', 'Space'."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "key": {"type": "string", "description": "Key name (Playwright format)"}
            },
            "required": ["key"],
        },
    },
    {
        "name": "scroll",
        "description": "Scroll the page to reveal more content.",
        "input_schema": {
            "type": "object",
            "properties": {
                "direction": {
                    "type": "string",
                    "enum": ["down", "up", "left", "right"],
                    "description": "Scroll direction",
                },
                "amount": {
                    "type": "integer",
                    "description": "Pixels to scroll (default: 500)",
                },
            },
            "required": ["direction"],
        },
    },
    {
        "name": "hover",
        "description": (
            "Hover over an element to reveal tooltips or dropdown menus. "
            "Target by index, coordinates, or CSS selector."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "index":    {"type": "integer", "description": "Element index from get_page_content"},
                "x":        {"type": "number",  "description": "X coordinate"},
                "y":        {"type": "number",  "description": "Y coordinate"},
                "selector": {"type": "string",  "description": "CSS selector"},
            },
        },
    },
    {
        "name": "select_option",
        "description": "Select an option from a dropdown (<select> element) by visible label or value.",
        "input_schema": {
            "type": "object",
            "properties": {
                "index":    {"type": "integer", "description": "Element index of the <select> from get_page_content"},
                "selector": {"type": "string",  "description": "CSS selector for the <select>"},
                "value":    {"type": "string",  "description": "Option value attribute"},
                "label":    {"type": "string",  "description": "Option visible text"},
            },
        },
    },
    {
        "name": "wait",
        "description": "Wait for a number of seconds (use after actions that trigger loading).",
        "input_schema": {
            "type": "object",
            "properties": {
                "seconds": {"type": "number", "description": "Seconds to wait (default: 2)"}
            },
        },
    },
    {
        "name": "go_back",
        "description": "Navigate back to the previous page in browser history.",
        "input_schema": {"type": "object", "properties": {}},
    },
    {
        "name": "execute_js",
        "description": (
            "Execute JavaScript in the page context and return the result. "
            "Useful for extracting data, reading hidden state, or triggering complex interactions."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "script": {"type": "string", "description": "JavaScript expression to evaluate"}
            },
            "required": ["script"],
        },
    },
    {
        "name": "ask_user",
        "description": (
            "Ask the user for information you cannot find on the page "
            "(e.g. credentials, personal data, confirmation). "
            "Use sparingly — only when genuinely blocked."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "question": {"type": "string", "description": "Clear question for the user"}
            },
            "required": ["question"],
        },
    },
    {
        "name": "task_complete",
        "description": (
            "Signal that the task has been fully completed. "
            "Include a human-readable summary and any extracted result."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "summary": {"type": "string", "description": "What was accomplished"},
                "result":  {"type": "string", "description": "Key output or extracted data (if any)"},
            },
            "required": ["summary"],
        },
    },
]

# ─── Execution dispatcher ──────────────────────────────────────────────────────

async def execute_tool(
    browser: BrowserManager,
    tool_name: str,
    tool_input: Dict[str, Any],
    ask_user_fn: Optional[Callable[[str], Coroutine]] = None,
) -> Dict[str, Any]:
    """Execute a tool and return a result dict."""

    if tool_name == "think":
        return {"ok": True}

    if tool_name == "screenshot":
        data = await browser.screenshot()
        if data.startswith("error:"):
            return {"error": data}
        return {"screenshot": data}

    if tool_name == "get_page_content":
        content = await browser.get_page_content()
        return {"content": content}

    if tool_name == "navigate":
        result = await browser.navigate(tool_input.get("url", ""))
        return {"result": result}

    if tool_name == "click":
        result = await browser.click(
            index=tool_input.get("index"),
            text=tool_input.get("text"),
            selector=tool_input.get("selector"),
            x=tool_input.get("x"),
            y=tool_input.get("y"),
        )
        return {"result": result}

    if tool_name == "type_text":
        result = await browser.type_text(
            text=tool_input.get("text", ""),
            index=tool_input.get("index"),
            selector=tool_input.get("selector"),
            clear_first=tool_input.get("clear_first", True),
        )
        return {"result": result}

    if tool_name == "press_key":
        result = await browser.press_key(tool_input.get("key", "Enter"))
        return {"result": result}

    if tool_name == "scroll":
        result = await browser.scroll(
            direction=tool_input.get("direction", "down"),
            amount=tool_input.get("amount", 500),
        )
        return {"result": result}

    if tool_name == "hover":
        result = await browser.hover(
            index=tool_input.get("index"),
            x=tool_input.get("x"),
            y=tool_input.get("y"),
            selector=tool_input.get("selector"),
        )
        return {"result": result}

    if tool_name == "select_option":
        result = await browser.select_option(
            index=tool_input.get("index"),
            selector=tool_input.get("selector"),
            value=tool_input.get("value"),
            label=tool_input.get("label"),
        )
        return {"result": result}

    if tool_name == "wait":
        result = await browser.wait(tool_input.get("seconds", 2.0))
        return {"result": result}

    if tool_name == "go_back":
        result = await browser.go_back()
        return {"result": result}

    if tool_name == "execute_js":
        result = await browser.execute_js(tool_input.get("script", ""))
        return {"result": result}

    if tool_name == "ask_user":
        question = tool_input.get("question", "")
        if ask_user_fn:
            answer = await ask_user_fn(question)
        else:
            answer = input(f"\n[Agent asks] {question}\nYour answer: ").strip()
        return {"answer": answer}

    if tool_name == "task_complete":
        return {
            "done": True,
            "summary": tool_input.get("summary", ""),
            "result":  tool_input.get("result", ""),
        }

    return {"error": f"Unknown tool: {tool_name}"}
