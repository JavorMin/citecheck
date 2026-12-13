"""All settings in one place. Env vars (or a .env file) override the defaults."""
import os
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _load_dotenv(path: Path) -> None:
    # Minimal .env reader: KEY=VALUE lines, '#' comments. Real env vars win.
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            if value.strip():
                os.environ.setdefault(key.strip(), value.strip())


_load_dotenv(ROOT / ".env")

# Section 10 of the plan: per-depth budgets.
BUDGETS = {
    "quick": {"searches": 8, "pages": 10, "rounds": 4, "seconds": 180},
    "standard": {"searches": 16, "pages": 24, "rounds": 6, "seconds": 360},
    "deep": {"searches": 30, "pages": 45, "rounds": 8, "seconds": 720},
}


def _llm_mode() -> str:
    mode = os.getenv("LLM_MODE", "auto").lower()
    if mode in ("claude", "offline"):
        return mode
    has_cred = os.getenv("ANTHROPIC_API_KEY") or os.getenv("ANTHROPIC_AUTH_TOKEN")
    return "claude" if has_cred else "offline"


def _search_mode() -> str:
    if os.getenv("FIXTURE_MODE", "0") == "1" or not os.getenv("SEARCH_API_KEY"):
        return "fixture"
    provider = os.getenv("SEARCH_PROVIDER", "tavily").lower()
    if provider != "tavily":   # fail loudly rather than silently searching the fixture corpus
        raise ValueError(f"SEARCH_PROVIDER={provider} is not implemented; use tavily, or unset SEARCH_API_KEY")
    return provider


@dataclass
class Settings:
    model: str = os.getenv("CLAUDE_MODEL", "claude-opus-5-5")
    llm_mode: str = field(default_factory=_llm_mode)          # claude | offline
    search_mode: str = field(default_factory=_search_mode)    # tavily | fixture
    search_api_key: str = os.getenv("SEARCH_API_KEY", "")
    db_path: Path = Path(os.getenv("DB_PATH", str(ROOT / "data" / "citecheck.sqlite3")))
    fixture_dir: Path = Path(os.getenv("FIXTURE_DIR", str(ROOT / "fixtures" / "web")))
    fixture_port: int = 8114
    max_run_cost_usd: float = float(os.getenv("MAX_RUN_COST_USD", "1.50"))
    max_run_tokens: int = 2_000_000
    fetch_max_bytes: int = 5 * 1024 * 1024
    fetch_timeout_s: float = 15.0
    fetch_max_redirects: int = 5
    page_chars_to_model: int = 30_000

    def mode(self) -> dict:
        return {"llm": self.llm_mode, "search": self.search_mode,
                "offline": self.llm_mode != "claude" or self.search_mode == "fixture"}


S = Settings()
