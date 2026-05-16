"""
Autonomous browser agent using the ReAct pattern (Reason + Act + Observe).

Advanced patterns implemented:
  1. ReAct loop       — explicit think → act → observe cycle via `think` tool
  2. Multi-modal      — agent sees both DOM structure AND screenshots
  3. Context pruning  — old turns are summarised when the window grows large
  4. Error resilience — multiple fallback strategies in browser.py; agent retries on failure
  5. User handoff     — agent pauses and asks user only when genuinely blocked
"""

from __future__ import annotations

import asyncio
import json
import os
from typing import Any, Callable, Coroutine, Dict, List, Optional

import anthropic
from rich.console import Console
from rich.panel import Panel

from browser import BrowserManager
from tools import TOOLS, execute_tool

console = Console()

# ─── System prompt ─────────────────────────────────────────────────────────────

SYSTEM_PROMPT = """\
You are an autonomous web browser agent. You operate a real Chromium browser to complete tasks.

## Workflow — ReAct pattern
For every step:
1. THINK  — call `think` to reason: what do I see? what should I do next?
2. ACT    — call the appropriate browser tool
3. OBSERVE — examine the tool result (or take a screenshot)
4. REPEAT until done

## Rules
- Always start a task by taking a **screenshot** to see the current state.
- After navigation or after clicking something that might load a new page, take a screenshot or call get_page_content to verify.
- Call `get_page_content` to see indexed interactive elements before clicking.
- Prefer clicking by **element index** (from get_page_content) — it is the most reliable.
- Use **text**-based clicking for clearly-labelled buttons / links.
- Use **coordinates** only when you can identify the target position from a screenshot.
- Never hard-code page structure assumptions — always observe first.
- Handle cookie banners, consent dialogs, and popups autonomously (close or accept them).
- If one approach fails, try an alternative. Think before retrying.
- Call `ask_user` ONLY when you are completely blocked and need information unavailable on the page.
- Call `task_complete` as soon as the task is finished — include a clear summary and any extracted result.
- Be efficient: aim to complete tasks in ≤ 30 actions.

## Page interaction tips
- Search boxes: click the box, type the query, press Enter (or click Search button).
- Dropdowns: click to open, then click an option (or use `select_option` for <select>).
- Forms: fill each field by index, then submit.
- Infinite scroll / pagination: scroll down to load more, or click "Next".
- If a page looks broken or empty, wait 2 s then take a screenshot.
"""

# ─── Formatting helpers ────────────────────────────────────────────────────────

ACTION_ICONS = {
    "think":            ("💭", "blue"),
    "screenshot":       ("📸", "dim"),
    "get_page_content": ("📄", "dim"),
    "navigate":         ("🌐", "cyan"),
    "click":            ("🖱 ", "yellow"),
    "type_text":        ("⌨ ", "magenta"),
    "press_key":        ("↵ ", "magenta"),
    "scroll":           ("↕ ", "blue"),
    "hover":            ("👆", "blue"),
    "select_option":    ("▼ ", "yellow"),
    "wait":             ("⏳", "dim"),
    "go_back":          ("⬅ ", "cyan"),
    "execute_js":       ("⚡", "orange3"),
    "ask_user":         ("❓", "bold red"),
    "task_complete":    ("✅", "bold green"),
}

def _fmt_input(tool_name: str, tool_input: Dict) -> str:
    if tool_name == "think":
        return ""
    s = json.dumps(tool_input, ensure_ascii=False)
    return s[:120] + ("…" if len(s) > 120 else "")

def _fmt_result(tool_name: str, result: Dict) -> str:
    if tool_name in ("think", "screenshot"):
        return ""
    r = result.get("result") or result.get("content") or result.get("answer") or ""
    if isinstance(r, str):
        return r[:180] + ("…" if len(r) > 180 else "")
    return str(r)[:180]


# ─── Agent ─────────────────────────────────────────────────────────────────────

class BrowserAgent:
    def __init__(self, model: str = "claude-opus-4-7", max_iterations: int = 60):
        self.model = model
        self.max_iterations = max_iterations
        self.browser = BrowserManager()
        self.client = anthropic.Anthropic()
        self._history: List[Dict] = []

    # ── Lifecycle ──────────────────────────────────────────────────────────────

    async def start(self, headless: bool = False):
        await self.browser.start(headless=headless)

    async def stop(self):
        await self.browser.close()

    # ── Core loop ──────────────────────────────────────────────────────────────

    async def run_task(
        self,
        task: str,
        ask_user_fn: Optional[Callable[[str], Coroutine]] = None,
    ) -> str:
        """Execute a task autonomously. Returns a completion summary."""
        self._history = [{
            "role": "user",
            "content": (
                f"Task: {task}\n\n"
                "Start by taking a screenshot to see the current browser state."
            ),
        }]

        for iteration in range(1, self.max_iterations + 1):
            console.print(f"\n[dim]─── step {iteration}/{self.max_iterations} ───[/dim]")

            # Prune context if it's getting large
            await self._maybe_prune_context()

            # ── Call Claude ─────────────────────────────────────────────────
            try:
                response = self.client.messages.create(
                    model=self.model,
                    max_tokens=4096,
                    system=SYSTEM_PROMPT,
                    tools=TOOLS,
                    messages=self._history,
                )
            except anthropic.RateLimitError:
                console.print("[yellow]Rate limited — waiting 20 s…[/yellow]")
                await asyncio.sleep(20)
                continue
            except Exception as e:
                console.print(f"[red]API error: {e}[/red]")
                await asyncio.sleep(5)
                continue

            # ── Process response ────────────────────────────────────────────
            assistant_blocks: List[Dict] = []
            tool_calls = []

            for block in response.content:
                if block.type == "text":
                    if block.text.strip():
                        console.print(f"[white]{block.text}[/white]")
                    assistant_blocks.append({"type": "text", "text": block.text})
                elif block.type == "tool_use":
                    tool_calls.append(block)
                    assistant_blocks.append({
                        "type": "tool_use",
                        "id":    block.id,
                        "name":  block.name,
                        "input": block.input,
                    })

            self._history.append({"role": "assistant", "content": assistant_blocks})

            if not tool_calls:
                console.print("[yellow]Agent produced no tool calls — stopping.[/yellow]")
                return "Task ended without explicit completion."

            # ── Execute tools ───────────────────────────────────────────────
            tool_results: List[Dict] = []
            task_done = False
            final_summary = ""

            for tc in tool_calls:
                icon, color = ACTION_ICONS.get(tc.name, ("🔧", "white"))
                inp_str = _fmt_input(tc.name, tc.input)

                if tc.name == "think":
                    thought = tc.input.get("thought", "")
                    console.print(Panel(
                        f"[italic dim]{thought}[/italic dim]",
                        title="[bold blue]Thinking[/bold blue]",
                        border_style="blue dim",
                        expand=False,
                    ))
                elif tc.name == "task_complete":
                    final_summary = tc.input.get("summary", "")
                    result_text   = tc.input.get("result", "")
                    console.print(Panel(
                        f"[green]{final_summary}[/green]"
                        + (f"\n\n[dim]{result_text}[/dim]" if result_text else ""),
                        title="[bold green]✅  Task Complete[/bold green]",
                        border_style="green",
                    ))
                else:
                    console.print(
                        f"[{color}]{icon}  {tc.name}[/{color}]  [dim]{inp_str}[/dim]"
                    )

                result = await execute_tool(
                    self.browser, tc.name, tc.input, ask_user_fn
                )

                # Print action outcome
                res_str = _fmt_result(tc.name, result)
                if res_str:
                    console.print(f"   [dim]→ {res_str}[/dim]")

                if tc.name == "task_complete":
                    task_done = True

                # Build tool_result content for Claude
                content = self._build_tool_result_content(tc.name, result)
                tool_results.append({
                    "type":        "tool_result",
                    "tool_use_id": tc.id,
                    "content":     content,
                })

                # Small pause between real browser actions
                if tc.name not in ("think", "task_complete", "wait"):
                    await asyncio.sleep(0.4)

            self._history.append({"role": "user", "content": tool_results})

            if task_done:
                return final_summary

        console.print(f"[yellow]Reached max iterations ({self.max_iterations})[/yellow]")
        return "Max iterations reached."

    # ── Context management ────────────────────────────────────────────────────

    async def _maybe_prune_context(self):
        """
        When the conversation grows large, summarise older turns so we stay
        within Claude's effective context window without losing task progress.
        """
        # Rough token estimate: 1 token ≈ 4 chars
        total_chars = sum(len(str(m.get("content", ""))) for m in self._history)
        if total_chars < 80_000 or len(self._history) < 12:
            return

        console.print("[dim]Summarising earlier context…[/dim]")

        old_turns = self._history[:-8]  # keep last 8 turns verbatim
        summary_prompt = (
            "You are summarising a browser agent session. "
            "Describe what has been done so far in 5 bullet points, "
            "including the current page URL and key findings. Be concise."
        )
        try:
            resp = self.client.messages.create(
                model=self.model,
                max_tokens=600,
                system=summary_prompt,
                messages=[{"role": "user", "content": str(old_turns)[:15_000]}],
            )
            summary = resp.content[0].text
        except Exception:
            # If summarisation fails, just drop old turns
            summary = "(earlier context omitted due to length)"

        self._history = [
            {
                "role": "user",
                "content": f"[Session summary — earlier steps]\n{summary}",
            },
            {
                "role": "assistant",
                "content": "Understood. I'll continue from the current state.",
            },
        ] + self._history[-8:]

    # ── Tool result formatting ─────────────────────────────────────────────────

    @staticmethod
    def _build_tool_result_content(tool_name: str, result: Dict) -> List[Dict]:
        """Convert a tool result into the content list Claude expects."""
        if tool_name == "screenshot":
            data = result.get("screenshot", "")
            if data and not data.startswith("error"):
                return [{
                    "type": "image",
                    "source": {
                        "type":       "base64",
                        "media_type": "image/png",
                        "data":       data,
                    },
                }]
            return [{"type": "text", "text": result.get("error", "Screenshot failed")}]

        if tool_name == "think":
            return [{"type": "text", "text": "Thought noted."}]

        return [{"type": "text", "text": json.dumps(result, ensure_ascii=False)}]
