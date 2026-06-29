"""Central configuration, loaded from environment / .env."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()

ROOT = Path(__file__).resolve().parent
OUTPUT_DIR = ROOT / "output"
DATA_DIR = ROOT / "data"
OUTPUT_DIR.mkdir(exist_ok=True)
DATA_DIR.mkdir(exist_ok=True)


def _bool(key: str, default: bool) -> bool:
    return os.getenv(key, str(default)).strip().lower() in {"1", "true", "yes", "on"}


def _float(key: str, default: float) -> float:
    try:
        return float(os.getenv(key, default))
    except (TypeError, ValueError):
        return default


def _int(key: str, default: int) -> int:
    try:
        return int(os.getenv(key, default))
    except (TypeError, ValueError):
        return default


def _load_proxies() -> list[str]:
    """Read proxies.txt (one proxy per line) when USE_PROXY_FILE=true."""
    if not _bool("USE_PROXY_FILE", False):
        single = os.getenv("PROXY", "").strip()
        return [single] if single else []
    f = ROOT.parent / "proxies.txt"
    if not f.exists():
        return []
    return [ln.strip() for ln in f.read_text().splitlines() if ln.strip() and not ln.startswith("#")]


def _chrome_path() -> str:
    """Auto-detect system Chrome on Windows (preferred by nodriver for real TLS fingerprint)."""
    candidates = [
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
        os.path.expandvars(r"%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe"),
    ]
    for p in candidates:
        if Path(p).exists():
            return p
    return ""  # nodriver will use its fallback


@dataclass(frozen=True)
class Settings:
    base_url: str = os.getenv("BASE_URL", "https://doradobet.com")
    start_path: str = os.getenv("START_PATH", "/home")
    headless: bool = _bool("HEADLESS", True)
    min_delay: float = _float("MIN_DELAY", 1.5)
    max_delay: float = _float("MAX_DELAY", 4.5)
    nav_timeout: int = _int("NAV_TIMEOUT", 45000)
    capture_window: int = _int("CAPTURE_WINDOW", 15000)
    rotate_ua: bool = _bool("ROTATE_UA", True)
    persist_session: bool = _bool("PERSIST_SESSION", True)
    output_format: str = os.getenv("OUTPUT_FORMAT", "all").lower()
    proxies: list[str] = field(default_factory=_load_proxies)
    # Account credentials — required for login-gated betting content
    doradobet_user: str = os.getenv("DORADOBET_USER", "")
    doradobet_pass: str = os.getenv("DORADOBET_PASS", "")
    # nodriver: use system Chrome for real TLS fingerprint (auto-detected)
    chrome_path: str = field(default_factory=_chrome_path)

    @property
    def start_url(self) -> str:
        return f"{self.base_url.rstrip('/')}{self.start_path}"


settings = Settings()
