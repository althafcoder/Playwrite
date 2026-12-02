"""Project path resolution anchored to the package location, not CWD."""

from __future__ import annotations

from pathlib import Path

# <project_root>/code/engine/paths.py -> parents[2] is <project_root>
ENGINE_DIR = Path(__file__).resolve().parent
CODE_DIR = ENGINE_DIR.parent
PROJECT_ROOT = CODE_DIR.parent

BOTS_DIR = PROJECT_ROOT / "bots"
INSTRUCTIONS_DIR = PROJECT_ROOT / "instructions"
PROFILES_DIR = PROJECT_ROOT / "profiles"
RUNTIME_DIR = PROJECT_ROOT / "runtime"
RUNS_DIR = RUNTIME_DIR / "runs"
BROWSER_PROFILES_DIR = RUNTIME_DIR / "browser_profiles"
CHECKPOINT_DB_PATH = RUNTIME_DIR / "checkpoints.sqlite"
DEFAULT_ENV_PATH = CODE_DIR / ".env"

DEFAULT_DOWNLOAD_ROOT = Path(r"C:\Users\c1755\Documents\automation folder")


def get_bot_dir(bot_id: str) -> Path:
    return BOTS_DIR / bot_id


def get_bot_config_path(bot_id: str) -> Path:
    return get_bot_dir(bot_id) / "bot.json"


def get_instructions_dir(bot_id: str) -> Path:
    return INSTRUCTIONS_DIR / bot_id


def get_reference_images_dir(bot_id: str) -> Path:
    return get_instructions_dir(bot_id) / "reference_images"


def get_run_dir(bot_id: str, run_id: str) -> Path:
    return RUNS_DIR / bot_id / run_id


def ensure_runtime_dirs(bot_id: str | None = None, run_id: str | None = None) -> None:
    RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
    RUNS_DIR.mkdir(parents=True, exist_ok=True)
    if bot_id and run_id:
        get_run_dir(bot_id, run_id).mkdir(parents=True, exist_ok=True)
