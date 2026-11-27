from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Optional

PROJECT_DIR = Path(__file__).resolve().parent
DEFAULT_CONFIG_PATH = PROJECT_DIR / "config.json"


@dataclass
class AgentConfig:
    vault_path: Path
    journal_path: Path
    desktop_path: Path
    pin_file: Optional[str] = None
    todo_sources: Optional[List[str]] = field(default_factory=lambda: ["Agent/Drafts"])
    todo_days: Optional[int] = None
    share_desktop_names: bool = False
    gemini_api_key: Optional[str] = None
    gemini_model: str = "gemini-2.5-flash"
    dry_open: bool = False
    use_fake_model: bool = False
    max_loop_calls: int = 3
    loop_timeout_sec: float = 20.0


def load_config(config_path: Optional[Path] = None) -> AgentConfig:
    cfg_file = config_path or Path(os.environ.get("AGENT_CONFIG", str(DEFAULT_CONFIG_PATH)))
    raw = {}
    if cfg_file.exists():
        raw = json.loads(cfg_file.read_text(encoding="utf-8"))

    vault_str = os.environ.get("AGENT_VAULT_PATH") or raw.get("vault_path") or str(PROJECT_DIR / "test_vault")
    journal_str = os.environ.get("AGENT_JOURNAL_PATH") or raw.get("journal_path") or str(PROJECT_DIR / "journal.jsonl")
    desktop_str = os.environ.get("AGENT_DESKTOP_PATH") or raw.get("desktop_path") or str(Path.home() / "Desktop")

    raw_sources = raw.get("todo_sources")
    todo_sources: Optional[List[str]]
    if raw_sources is None:
        todo_sources = ["Agent/Drafts"] if cfg_file.exists() else None
    elif isinstance(raw_sources, list):
        todo_sources = [str(s).strip() for s in raw_sources if str(s).strip()]
    else:
        todo_sources = ["Agent/Drafts"]

    raw_days = raw.get("todo_days")
    todo_days = int(raw_days) if isinstance(raw_days, int) else (None if todo_sources else 14)

    return AgentConfig(
        vault_path=Path(vault_str).expanduser(),
        journal_path=Path(journal_str).expanduser(),
        desktop_path=Path(desktop_str).expanduser(),
        pin_file=os.environ.get("AGENT_PIN_FILE") or raw.get("pin_file"),
        todo_sources=todo_sources,
        todo_days=todo_days,
        share_desktop_names=bool(raw.get("share_desktop_names", False)),
        gemini_api_key=os.environ.get("GEMINI_API_KEY") or raw.get("gemini_api_key"),
        gemini_model=os.environ.get("GEMINI_MODEL") or raw.get("gemini_model") or "gemini-2.5-flash",
        dry_open=os.environ.get("AGENT_DRY_OPEN", "").lower() in ("1", "true", "yes") or bool(raw.get("dry_open", False)),
        use_fake_model=os.environ.get("AGENT_USE_FAKE_MODEL", "").lower() in ("1", "true", "yes") or bool(raw.get("use_fake_model", False)),
        max_loop_calls=int(raw.get("max_loop_calls", 3)),
        loop_timeout_sec=float(raw.get("loop_timeout_sec", 20.0)),
    )
