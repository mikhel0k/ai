"""
Terminal entry-point for the Browser AI Agent.

Usage:
    python main.py
    python main.py "Find the top 5 trending repos on GitHub today"
"""

from __future__ import annotations

import asyncio
import os
import sys

from dotenv import load_dotenv
from rich.console import Console
from rich.panel import Panel
from rich.prompt import Prompt

from agent import BrowserAgent

load_dotenv()
console = Console()

EXAMPLES = [
    "Go to github.com/trending and list the top 5 repos with their stars",
    "Search for 'Python async tutorial' on YouTube and tell me the top 3 results",
    "Find the latest MacBook Pro on apple.com and tell me its starting price",
    "Go to news.ycombinator.com and summarise the top 3 stories",
    "Search Wikipedia for 'Transformer (machine learning)' and give me the first paragraph",
]


async def ask_user_fn(question: str) -> str:
    """Called by the agent when it needs user input."""
    console.print(f"\n[bold red]❓ Agent needs your input:[/bold red]")
    console.print(f"   {question}")
    loop = asyncio.get_event_loop()
    return await loop.run_in_executor(
        None, lambda: Prompt.ask("[cyan]  Your answer[/cyan]")
    )


async def run(initial_task: str | None = None):
    # ── Pre-flight checks ──────────────────────────────────────────────────────
    api_key = os.getenv("ANTHROPIC_API_KEY")
    if not api_key:
        console.print(
            "[red bold]Error:[/red bold] ANTHROPIC_API_KEY not set.\n"
            "[dim]Export it:  export ANTHROPIC_API_KEY=sk-ant-…[/dim]"
        )
        sys.exit(1)

    model    = os.getenv("CLAUDE_MODEL", "claude-opus-4-7")
    headless = os.getenv("HEADLESS", "false").lower() == "true"

    # ── Banner ─────────────────────────────────────────────────────────────────
    console.print(Panel.fit(
        "[bold blue]🤖  Browser AI Agent[/bold blue]\n"
        "[dim]Autonomous web control powered by Claude[/dim]\n"
        f"[dim]Model: {model}   Headless: {headless}[/dim]",
        border_style="blue",
    ))

    # ── Start agent ────────────────────────────────────────────────────────────
    agent = BrowserAgent(model=model, max_iterations=60)

    console.print("[dim]Launching browser…[/dim]")
    await agent.start(headless=headless)
    console.print("[green]✓ Browser ready[/green]\n")

    if not initial_task:
        console.print("[dim]Example tasks:[/dim]")
        for ex in EXAMPLES:
            console.print(f"  [dim]• {ex}[/dim]")
        console.print()

    loop = asyncio.get_event_loop()

    try:
        while True:
            # Get task (from CLI arg or interactive prompt)
            if initial_task:
                task = initial_task
                initial_task = None  # only use once
            else:
                try:
                    task = await loop.run_in_executor(
                        None, lambda: Prompt.ask("[bold cyan]Task[/bold cyan]")
                    )
                except (EOFError, KeyboardInterrupt):
                    break

            task = task.strip()
            if not task:
                continue
            if task.lower() in ("quit", "exit", "q", "bye"):
                break

            console.print(Panel(
                f"[bold]{task}[/bold]",
                title="[cyan]▶  Running task[/cyan]",
                border_style="cyan",
            ))

            try:
                summary = await agent.run_task(task, ask_user_fn=ask_user_fn)
                console.print(f"\n[green]✓ Done:[/green] {summary}\n")
            except KeyboardInterrupt:
                console.print("\n[yellow]Task interrupted — ready for next task[/yellow]\n")

    finally:
        console.print("[dim]Closing browser…[/dim]")
        await agent.stop()
        console.print("[green]Goodbye![/green]")


def main():
    task = " ".join(sys.argv[1:]) or None
    asyncio.run(run(task))


if __name__ == "__main__":
    main()
