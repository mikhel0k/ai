"""Configuration loaded from environment / .env file."""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

# Load .env from the project root (the directory above this package).
PROJECT_ROOT = Path(__file__).resolve().parent.parent
# override=True ensures .env wins over any empty vars already in shell env
load_dotenv(PROJECT_ROOT / ".env", override=True)


@dataclass(frozen=True)
class Settings:
    openai_api_key: str
    openai_base_url: str | None
    model: str
    browser_profile_dir: Path
    browser_channel: str  # "chrome" or "" (use bundled chromium)
    headless: bool
    # Soft caps so the agent doesn't spin forever.
    max_steps: int = 60
    max_snapshot_elements: int = 80
    max_tool_result_chars: int = 4000
    snapshots_to_keep_full: int = 1
    mini_snapshot_chars: int = 2000
    step_delay_s: float = 4.0        # seconds between API calls (TPM headroom)
    max_consecutive_go_back: int = 3  # hard stop on go_back loops
    parallel_tool_calls: bool = False  # set True only for providers that support it (OpenAI)


def load_settings() -> Settings:
    api_key = os.getenv("OPENAI_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError(
            "OPENAI_API_KEY is not set. Copy .env.example to .env and fill it in."
        )
    base_url = os.getenv("OPENAI_BASE_URL", "").strip() or None
    profile = os.getenv("BROWSER_PROFILE_DIR", str(PROJECT_ROOT / "user_data"))
    headless = os.getenv("HEADLESS", "0").strip() in ("1", "true", "True")
    model = os.getenv("OPENAI_MODEL", "claude-sonnet-4-6").strip()
    channel = os.getenv("BROWSER_CHANNEL", "chrome").strip().lower()
    if channel == "chromium":
        channel = ""  # let Playwright pick the bundled one
    parallel = os.getenv("PARALLEL_TOOL_CALLS", "1").strip() not in ("0", "false", "False")
    return Settings(
        openai_api_key=api_key,
        openai_base_url=base_url,
        model=model,
        browser_profile_dir=Path(profile).expanduser().resolve(),
        browser_channel=channel,
        headless=headless,
        parallel_tool_calls=parallel,
    )
