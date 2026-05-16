"""ReAct-style agent loop on top of OpenAI-compatible Chat Completions API.

Works with any OpenAI-compatible endpoint (openai, z.ai, ollama, etc.) —
just set OPENAI_API_KEY and optionally OPENAI_BASE_URL in .env.

Key behaviours:
- One Chat Completions call per step, with tools attached.
- The assistant message can contain plain `content` (reasoning text) and
  zero or more `tool_calls`. Each tool result is added back as a role=tool
  message keyed by `tool_call_id`.
- Old page snapshots in history are collapsed to URL+TITLE stubs so the
  context window stays bounded (context compression).
- Errors come back as tool-result text starting with `ERROR:` — the model
  reflects on them and chooses a different action.
- `ask_user` pauses the loop and surfaces the question to the CLI; the
  CLI returns the answer as the next user message.
"""
from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass
from typing import Any, Callable, Optional

# Patterns in the model's reasoning that suggest it can't locate an element.
_CONFUSION_RE = re.compile(
    r"не\s*вижу|не\s*нашёл|не\s*нахожу|не\s*могу\s*найти|не\s*обнаружил|"
    r"отсутствует|нет\s*(поля|кнопки|элемента)|"
    r"don.t\s*see|can.?t\s*find|not\s*found|not\s*visible|no\s*(field|button|element)|"
    r"missing\s*(field|button|element)|doesn.t\s*(appear|show)|element\s*(is\s*)?missing",
    re.IGNORECASE,
)

from openai import BadRequestError, OpenAI, RateLimitError

from .browser import BrowserController
from .config import Settings
from .prompts import SYSTEM_PROMPT
from .tools import TOOLS, ToolDispatcher, ToolOutcome


REPLACED_MARKER = "[SNAPSHOT OMITTED - See latest tool result]"


@dataclass
class StepEvent:
    """Lightweight event surfaced to the UI/CLI after each tool call."""
    kind: str            # "thought" | "action" | "result" | "ask" | "done" | "error"
    text: str = ""
    tool_name: str = ""
    tool_input: dict[str, Any] | None = None


# ----------------------------------------------------------------------------
class Agent:
    def __init__(self, settings: Settings, browser: BrowserController,
                 on_event: Optional[Callable[[StepEvent], None]] = None) -> None:
        self.settings = settings
        self.browser = browser
        self.dispatcher = ToolDispatcher(
            browser,
            max_result_chars=settings.max_tool_result_chars,
            mini_snapshot_chars=settings.mini_snapshot_chars,
        )
        self.client = OpenAI(
            api_key=settings.openai_api_key,
            base_url=settings.openai_base_url,
            max_retries=0,  # retries are handled manually in _call_model
        )
        self.on_event = on_event or (lambda e: None)
        self.messages: list[dict[str, Any]] = [
            {"role": "system", "content": SYSTEM_PROMPT},
        ]
        self._step_count = 0
        self._consecutive_no_tool = 0
        self._consecutive_go_back = 0
        self._last_action: tuple[str, str] | None = None  # (tool_name, args_json)
        self._consecutive_same_action = 0
        self._real_actions = 0  # navigate/click/type_text/… calls so far
        self._last_element_count: int = 9999  # updated after every snapshot

    # ---- public API -----------------------------------------------------
    def run(self, user_task: str) -> str:
        """Run the agent until completion or a pause for user input."""
        # Embed the task into the system message so the model can't forget it.
        # This is especially important for smaller local models.
        self.messages[0]["content"] = (
            self.messages[0]["content"]
            + f"\n\n# YOUR CURRENT TASK\n{user_task}\n"
            "Execute this task EXACTLY as stated. Do not paraphrase, substitute, "
            "or change the goal. Use only the search terms and actions the task specifies."
        )
        self.messages.append({"role": "user", "content": user_task})

        steps_left = self.settings.max_steps
        while steps_left > 0:
            time.sleep(self.settings.step_delay_s)
            steps_left -= 1
            self._step_count += 1
            self._compress_old_snapshots()

            completion = self._call_model()
            msg = completion.choices[0].message

            # Surface the model's text (reasoning).
            if msg.content:
                self.on_event(StepEvent(kind="thought", text=msg.content.strip()))

            tool_calls = msg.tool_calls or []

            # Append assistant message verbatim — required for tool-call cycle.
            self.messages.append(_serialize_assistant(msg))

            if not tool_calls:
                # The model answered with plain text instead of acting.
                if self._consecutive_no_tool >= 1:
                    final = (msg.content or "").strip() or "(no output)"
                    self.on_event(StepEvent(kind="done", text=final))
                    return final
                self._consecutive_no_tool += 1
                self.messages.append({
                    "role": "user",
                    "content": (
                        "You MUST act through tools. Do NOT answer with plain "
                        "text. Call `snapshot`, `navigate`, or another tool to "
                        "make progress. If the task is finished, call "
                        "`complete(summary=...)`. If you truly need information, "
                        "call `ask_user(question=...)`."
                    ),
                })
                continue
            self._consecutive_no_tool = 0

            ask_question: str | None = None
            stop_summary: str | None = None
            for tc in tool_calls:
                name = tc.function.name
                try:
                    args = json.loads(tc.function.arguments or "{}")
                except json.JSONDecodeError as e:
                    args = {}
                    bad = ToolOutcome(text=f"ERROR: bad JSON arguments: {e}",
                                     is_error=True)
                    self.on_event(StepEvent(kind="error", text=bad.text,
                                            tool_name=name))
                    self.messages.append({
                        "role": "tool",
                        "tool_call_id": tc.id,
                        "content": bad.text,
                    })
                    continue

                # Hard stop on go_back loops — they inflate context rapidly.
                if name == "go_back":
                    self._consecutive_go_back += 1
                    if self._consecutive_go_back >= self.settings.max_consecutive_go_back:
                        loop_err = (
                            f"ERROR: go_back called {self._consecutive_go_back} times in a "
                            "row — you are stuck in a loop. Do NOT call go_back again. "
                            "Instead call navigate() with the exact URL you need, "
                            "or call snapshot() to re-assess the current page."
                        )
                        self.on_event(StepEvent(kind="error", text=loop_err,
                                                tool_name=name))
                        self.messages.append({
                            "role": "tool",
                            "tool_call_id": tc.id,
                            "content": loop_err,
                        })
                        continue
                else:
                    self._consecutive_go_back = 0

                # Guard: repeated identical action → inject error to break the loop.
                action_key = (name, tc.function.arguments or "{}")
                if action_key == self._last_action:
                    self._consecutive_same_action += 1
                else:
                    self._last_action = action_key
                    self._consecutive_same_action = 1
                if self._consecutive_same_action >= 3:
                    loop_err = (
                        f"ERROR: you called `{name}` with the same arguments "
                        f"{self._consecutive_same_action} times in a row and the page has not "
                        "changed. You are stuck in a loop. Do NOT repeat this action. "
                        "Instead: call `snapshot()` to reassess the current state, try a "
                        "completely different element or action, or call `ask_user()` if you "
                        "are unsure how to proceed."
                    )
                    self.on_event(StepEvent(kind="error", text=loop_err, tool_name=name))
                    self.messages.append({
                        "role": "tool",
                        "tool_call_id": tc.id,
                        "content": loop_err,
                    })
                    continue

                # Guard: complete() requires non-empty reasoning so the agent
                # can't hallucinate success without describing what it saw.
                if name == "complete":
                    reasoning = (msg.content or "").strip()
                    if not reasoning:
                        rejection = (
                            "ERROR: complete() rejected — no reasoning provided. "
                            "You MUST describe what you see on screen that confirms "
                            "success (e.g. 'I can see the confirmation message'). "
                            "Call snapshot() first, then complete() with your "
                            "verification in the thought text."
                        )
                        self.on_event(StepEvent(kind="error", text=rejection,
                                                tool_name=name))
                        self.messages.append({
                            "role": "tool",
                            "tool_call_id": tc.id,
                            "content": rejection,
                        })
                        continue

                # Guard: block ask_user before any real work has started.
                # Small models tend to ask "do you want to…?" confirmations
                # instead of just doing the task.
                _CONFIRMATION_RE = re.compile(
                    r"do you want|would you like|shall i|should i|"
                    r"хотите ли|хотели бы|можно ли|нужно ли|"
                    r"вы хотите|подтвердите|confirm",
                    re.IGNORECASE,
                )
                if name == "ask_user" and self._real_actions < 2:
                    q = args.get("question", "")
                    if _CONFIRMATION_RE.search(q):
                        rejection = (
                            "ERROR: ask_user() rejected — you are asking a "
                            "confirmation question before doing any real work. "
                            "The user already gave you a complete task. "
                            "DO NOT ask for permission — just execute the task: "
                            f"{self.messages[1]['content']}"
                        )
                        self.on_event(StepEvent(kind="error", text=rejection,
                                                tool_name=name))
                        self.messages.append({
                            "role": "tool",
                            "tool_call_id": tc.id,
                            "content": rejection,
                        })
                        continue

                # Guard: element ID out of range → immediate error.
                # Models sometimes hallucinate IDs larger than the snapshot has.
                _ELEMENT_TOOLS = {"click", "type_text", "hover",
                                  "select_option", "press_key"}
                if name in _ELEMENT_TOOLS and "element_id" in args:
                    eid = int(args["element_id"])
                    if eid > self._last_element_count:
                        bad_id_err = (
                            f"ERROR: element_id={eid} does not exist — the last "
                            f"snapshot only had {self._last_element_count} elements "
                            f"(valid range: 1–{self._last_element_count}). "
                            "You must use IDs from the CURRENT snapshot. "
                            "Call snapshot() to refresh, then pick the correct ID."
                        )
                        self.on_event(StepEvent(kind="error", text=bad_id_err,
                                                tool_name=name))
                        self.messages.append({
                            "role": "tool",
                            "tool_call_id": tc.id,
                            "content": bad_id_err,
                        })
                        continue

                # Count real browser interactions (not meta-tools).
                if name not in ("ask_user", "complete", "wait", "list_tabs"):
                    self._real_actions += 1

                self.on_event(StepEvent(kind="action", tool_name=name,
                                        tool_input=args))
                outcome: ToolOutcome = self.dispatcher.dispatch(name, args)
                if outcome.is_error:
                    self.on_event(StepEvent(kind="error", text=outcome.text,
                                            tool_name=name))
                else:
                    self.on_event(StepEvent(kind="result", text=outcome.text,
                                            tool_name=name))

                # Update element count after every snapshot-returning tool.
                if not outcome.is_error:
                    _count_m = re.search(
                        r"INTERACTIVE ELEMENTS \((\d+)", outcome.text)
                    if _count_m:
                        self._last_element_count = int(_count_m.group(1))

                self.messages.append({
                    "role": "tool",
                    "tool_call_id": tc.id,
                    "content": outcome.text,
                })
                if outcome.ask_user:
                    ask_question = outcome.ask_user
                if outcome.stop:
                    stop_summary = outcome.text

            if stop_summary is not None:
                self.on_event(StepEvent(kind="done", text=stop_summary))
                return stop_summary
            if ask_question is not None:
                self.on_event(StepEvent(kind="ask", text=ask_question))
                return f"__ASK__::{ask_question}"

            # If the model's thought expressed confusion about a missing element
            # and it didn't already call read_page or snapshot, nudge it to scan
            # the full page text before its next move.
            thought_text = (msg.content or "").strip()
            called_names = {tc.function.name for tc in tool_calls}
            if (thought_text
                    and _CONFUSION_RE.search(thought_text)
                    and not called_names & {"read_page", "snapshot"}):
                self.messages.append({
                    "role": "user",
                    "content": (
                        "HINT: Your reasoning suggests you cannot locate an element. "
                        "Call `read_page()` now to receive the full visible text of "
                        "the page — it may reveal buttons or fields that are hidden "
                        "from the compact snapshot (e.g. 'Приложить письмо', 'Add cover letter'). "
                        "After reading, use the IDs from the next snapshot to act."
                    ),
                })

        msg_text = f"Stopped after {self.settings.max_steps} steps without completion."
        self.on_event(StepEvent(kind="done", text=msg_text))
        return msg_text

    # ---- model call -----------------------------------------------------
    def _call_model(self):
        _retry_delays = [5, 10, 20]
        for attempt, delay in enumerate(_retry_delays + [None]):
            try:
                kwargs: dict[str, Any] = dict(
                    model=self.settings.model,
                    messages=self.messages,
                    tools=TOOLS,
                    tool_choice="required",
                    temperature=0,
                    max_tokens=500,
                )
                if self.settings.parallel_tool_calls:
                    kwargs["parallel_tool_calls"] = True
                return self.client.chat.completions.create(**kwargs)
            except BadRequestError as e:
                # Some providers (Gemini) reject "required" tool_choice or
                # unknown parameters — retry once with tool_choice="auto".
                err_str = str(e)
                self.on_event(StepEvent(kind="error",
                                        text=f"Bad request: {err_str[:300]}"))
                if "tool_choice" in err_str or attempt == 0:
                    self.on_event(StepEvent(kind="error",
                                            text="Retrying with tool_choice=auto…"))
                    return self.client.chat.completions.create(
                        model=self.settings.model,
                        messages=self.messages,
                        tools=TOOLS,
                        tool_choice="auto",
                        temperature=0,
                        max_tokens=500,
                    )
                raise
            except RateLimitError as e:
                err_str = str(e)
                # insufficient_quota is a billing error — retrying is pointless.
                if "insufficient_quota" in err_str or getattr(e, "code", "") == "insufficient_quota":
                    self.on_event(StepEvent(
                        kind="error",
                        text="Quota exhausted — please check billing for your API provider.",
                    ))
                    raise
                if delay is None:
                    raise
                wait = _parse_retry_after(err_str, fallback=float(delay))
                self.on_event(StepEvent(
                    kind="error",
                    text=f"Rate limit (429): {err_str[:200]} — waiting {wait:.1f}s (retry {attempt + 1}/3)…",
                ))
                time.sleep(wait)
            except Exception as e:
                self.on_event(StepEvent(kind="error", text=f"API error: {e}"))
                raise

    # ---- context compression -------------------------------------------
    def _compress_old_snapshots(self) -> None:
        """Replace ALL old snapshots with a stub — keep only the latest one full.

        The agent always re-snapshots before acting, so stale element IDs from
        previous steps are useless weight. Wiping them entirely (not even
        keeping URL/title) is the most aggressive token savings possible.
        """
        snapshot_indices: list[int] = []
        for i, m in enumerate(self.messages):
            if m.get("role") != "tool":
                continue
            content = m.get("content", "")
            if isinstance(content, str) and "INTERACTIVE ELEMENTS" in content:
                snapshot_indices.append(i)

        # Keep the latest snapshot intact; wipe everything older.
        for i in snapshot_indices[:-1]:
            self.messages[i]["content"] = REPLACED_MARKER


# ---------------------------------------------------------------------------
def _parse_retry_after(error_text: str, fallback: float) -> float:
    """Extract the suggested wait time from a 429 error message.

    Handles "try again in 452ms", "try again in 1.5s", "try again in 2s".
    Returns the parsed value (capped at 60s) + 1s buffer, or `fallback`.
    """
    m = re.search(r"try again in (\d+(?:\.\d+)?)\s*(ms|s)\b", error_text, re.IGNORECASE)
    if m:
        val, unit = float(m.group(1)), m.group(2).lower()
        seconds = val / 1000.0 if unit == "ms" else val
        return min(seconds + 1.0, 60.0)
    return fallback


def _serialize_assistant(msg) -> dict[str, Any]:
    """Convert an OpenAI ChatCompletionMessage into a plain dict for re-sending."""
    out: dict[str, Any] = {"role": "assistant", "content": msg.content}
    if msg.tool_calls:
        out["tool_calls"] = [
            {
                "id": tc.id,
                "type": "function",
                "function": {
                    "name": tc.function.name,
                    "arguments": tc.function.arguments or "{}",
                },
            }
            for tc in msg.tool_calls
        ]
    return out
