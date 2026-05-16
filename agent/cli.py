"""Interactive REPL for the browser agent.

Usage:
    python run.py
    (а потом просто пишете задачи в терминале; браузер открывается рядом)

Behaviour:
- Опускает browser, ждёт ввода задачи.
- Запускает агента, печатает мысли/действия в реальном времени.
- Если агент вызывает ask_user — приостанавливается, читает ответ,
  возвращает агенту, продолжает.
- После complete — снова ждёт следующую задачу. Можно набрать "q" чтобы
  выйти.
"""
from __future__ import annotations

import json
import subprocess
import sys
import time
import urllib.request
from typing import Any

from rich.console import Console
from rich.panel import Panel
from rich.text import Text

from .agent import Agent, StepEvent
from .browser import BrowserController
from .config import load_settings


console = Console()


def _render_event(event: StepEvent) -> None:
    if event.kind == "thought":
        console.print(Panel(Text(event.text, style="italic"),
                            title="💭 thinking", border_style="grey50"))
    elif event.kind == "action":
        args = json.dumps(event.tool_input, ensure_ascii=False, indent=2)
        console.print(Panel(
            Text(args, style="cyan"),
            title=f"⚙  {event.tool_name}", border_style="cyan",
        ))
    elif event.kind == "result":
        text = event.text
        if len(text) > 1500:
            text = text[:1500] + "\n…[truncated in console output]"
        console.print(Panel(text, title=f"← {event.tool_name}",
                            border_style="green"))
    elif event.kind == "error":
        console.print(Panel(event.text, title=f"✗ {event.tool_name} ERROR",
                            border_style="red"))
    elif event.kind == "ask":
        console.print(Panel(event.text, title="❓ agent asks", border_style="yellow"))
    elif event.kind == "done":
        console.print(Panel(event.text, title="✓ done", border_style="bright_green"))


def _read_task(prompt: str) -> str:
    try:
        return console.input(prompt).strip()
    except (EOFError, KeyboardInterrupt):
        return "q"


def _ensure_ollama(base_url: str | None) -> None:
    """If the base_url points to a local Ollama instance, make sure it's running."""
    if not base_url or "localhost" not in base_url and "127.0.0.1" not in base_url:
        return
    # Quick ping — if it responds, we're good.
    try:
        urllib.request.urlopen("http://localhost:11434", timeout=1)
        return
    except Exception:
        pass
    # Not running — start it in the background.
    console.print("[dim]Ollama не запущен — стартую…[/]")
    subprocess.Popen(
        ["ollama", "serve"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    # Wait up to 8 s for it to be ready.
    for _ in range(16):
        time.sleep(0.5)
        try:
            urllib.request.urlopen("http://localhost:11434", timeout=1)
            console.print("[green]Ollama запущен.[/]")
            return
        except Exception:
            pass
    console.print("[yellow]Ollama не ответил за 8 с — продолжаю на свой страх.[/]")


def main() -> None:
    settings = load_settings()
    _ensure_ollama(settings.openai_base_url)
    console.print(
        f"[bold]Browser agent[/bold]  model=[cyan]{settings.model}[/]  "
        f"profile=[dim]{settings.browser_profile_dir}[/]  "
        f"headless={settings.headless}\n"
        "Запускаю браузер…"
    )

    browser = BrowserController(profile_dir=settings.browser_profile_dir,
                                headless=settings.headless,
                                channel=settings.browser_channel)
    browser.start()
    agent = Agent(settings, browser, on_event=_render_event)

    console.print(
        "[green]Готов.[/] Напишите задачу (для выхода — `q`). "
        "Например: \"открой ya.ru и расскажи, что в топ-новостях\".\n"
    )
    pending_question: str | None = None
    try:
        while True:
            if pending_question:
                prompt_text = f"[bold yellow]agent → you:[/] {pending_question}\n[bold]your answer ›[/] "
                answer = _read_task(prompt_text)
                if answer.lower() in ("q", "quit", "exit"):
                    break
                if not answer:
                    continue
                pending_question = None
                result = agent.run(answer)
            else:
                task = _read_task("[bold]task ›[/] ")
                if task.lower() in ("q", "quit", "exit"):
                    break
                if not task:
                    continue
                result = agent.run(task)

            if result.startswith("__ASK__::"):
                pending_question = result[len("__ASK__::"):]
                continue
    finally:
        console.print("[dim]Закрываю браузер…[/]")
        browser.close()


if __name__ == "__main__":
    main()
