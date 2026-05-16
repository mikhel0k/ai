"""Legacy standalone prototype (single-file agent).

For production use, run via `python run.py` which uses the full agent package.
This file is kept as a minimal reference implementation.
"""
import json
import os
from pathlib import Path

import anthropic
from dotenv import load_dotenv
from playwright.sync_api import sync_playwright

load_dotenv(Path(__file__).parent / ".env")

client = anthropic.Anthropic(api_key=os.getenv("ANTHROPIC_API_KEY", ""))

EXTRACT_ELEMENTS_JS = """
() => {
    let items = [];
    let idCounter = 1;
    const elements = document.querySelectorAll(
        'a, button, input, textarea, select, [role="button"], [role="link"], [role="checkbox"]'
    );
    elements.forEach(el => {
        const rect = el.getBoundingClientRect();
        if (rect.width > 0 && rect.height > 0 && rect.top >= 0 && rect.top <= window.innerHeight) {
            let text = el.getAttribute('aria-label') || el.getAttribute('data-tooltip')
                       || el.title || el.innerText || el.value || el.placeholder || '';
            text = text.trim().replace(/\\n/g, ' ').substring(0, 70);
            if (text) {
                el.setAttribute('data-ai-id', idCounter);
                items.push({ id: idCounter, tag: el.getAttribute('role') || el.tagName.toLowerCase(), text });
                idCounter++;
            }
        }
    });
    return items;
}
"""

TOOLS = [
    {
        "name": "click_element",
        "description": "Click an element on the page by its ID.",
        "input_schema": {
            "type": "object",
            "properties": {"element_id": {"type": "integer"}},
            "required": ["element_id"],
        },
    },
    {
        "name": "type_text",
        "description": "Type text into an input field by its ID.",
        "input_schema": {
            "type": "object",
            "properties": {
                "element_id": {"type": "integer"},
                "text": {"type": "string"},
            },
            "required": ["element_id", "text"],
        },
    },
    {
        "name": "press_enter",
        "description": "Press the Enter key.",
        "input_schema": {"type": "object", "properties": {}, "required": []},
    },
    {
        "name": "finish_task",
        "description": "Signal the task is complete with a summary.",
        "input_schema": {
            "type": "object",
            "properties": {"result": {"type": "string"}},
            "required": ["result"],
        },
    },
]

SYSTEM = (
    "You are an autonomous browser-control agent. You see a list of elements "
    "with IDs. Use only the IDs from the current list. When done call finish_task."
)


class WebAgent:
    def __init__(self) -> None:
        self.messages: list[dict] = []

    def run(self, task: str) -> None:
        self.messages.append({"role": "user", "content": f"Task: {task}"})

        with sync_playwright() as p:
            print("Connecting to Chrome on port 9222…")
            try:
                browser = p.chromium.connect_over_cdp("http://localhost:9222")
            except Exception:
                print("Could not connect. Launch Chrome with --remote-debugging-port=9222")
                return

            context = browser.contexts[0]
            page = context.pages[0] if context.pages else context.new_page()
            print(f"Running on: {page.url}")

            while True:
                page.wait_for_timeout(2000)
                elements = page.evaluate(EXTRACT_ELEMENTS_JS)
                self.messages.append({
                    "role": "user",
                    "content": f"Elements:\n{json.dumps(elements, ensure_ascii=False)}",
                })

                response = client.messages.create(
                    model=os.getenv("ANTHROPIC_MODEL", "claude-sonnet-4-6"),
                    max_tokens=1024,
                    system=SYSTEM,
                    tools=TOOLS,
                    tool_choice={"type": "auto"},
                    messages=self.messages,
                )

                # Serialize assistant turn
                self.messages.append({
                    "role": "assistant",
                    "content": [
                        ({"type": "text", "text": b.text}
                         if b.type == "text"
                         else {"type": "tool_use", "id": b.id, "name": b.name, "input": b.input})
                        for b in response.content
                    ],
                })

                tool_results = []
                done = False
                for block in response.content:
                    if block.type == "text" and block.text:
                        print(f"Agent: {block.text}")
                    elif block.type == "tool_use":
                        name = block.name
                        args = block.input or {}
                        print(f"Tool call: {name}({args})")
                        result = ""
                        try:
                            if name == "click_element":
                                loc = page.locator(f'[data-ai-id="{args["element_id"]}"]')
                                if loc.count() > 0:
                                    loc.click()
                                    result = f"Clicked {args['element_id']}"
                                else:
                                    result = f"Element {args['element_id']} not found"
                            elif name == "type_text":
                                loc = page.locator(f'[data-ai-id="{args["element_id"]}"]')
                                if loc.count() > 0:
                                    loc.fill(args["text"])
                                    result = f"Typed into {args['element_id']}"
                                else:
                                    result = f"Element {args['element_id']} not found"
                            elif name == "press_enter":
                                page.keyboard.press("Enter")
                                result = "Pressed Enter"
                            elif name == "finish_task":
                                print(f"\nDone: {args.get('result', '')}")
                                browser.disconnect()
                                done = True
                                result = "Task complete"
                        except Exception as e:
                            result = f"Error: {e}"

                        tool_results.append({
                            "type": "tool_result",
                            "tool_use_id": block.id,
                            "content": result,
                        })

                if tool_results:
                    self.messages.append({"role": "user", "content": tool_results})
                if done:
                    return


if __name__ == "__main__":
    print("Make sure Chrome is running with --remote-debugging-port=9222")
    task = input("Task: ")
    WebAgent().run(task)
