"""Loads YAML configuration. All categories, rules and the KB live outside the code."""
from __future__ import annotations

import os
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parent.parent
CONFIG_DIR = Path(os.environ.get("HELPDESK_CONFIG_DIR", ROOT / "config"))


def _load(name: str) -> dict[str, Any]:
    with open(CONFIG_DIR / name, encoding="utf-8") as fh:
        return yaml.safe_load(fh) or {}


@dataclass(frozen=True)
class Config:
    rules: dict[str, Any]
    kb: dict[str, Any]
    directory: dict[str, Any]

    @property
    def category_names(self) -> list[str]:
        return [c["name"] for c in self.rules["categories"]]


@lru_cache(maxsize=1)
def load_config() -> Config:
    return Config(
        rules=_load("rules.yaml"),
        kb=_load("knowledge_base.yaml"),
        directory=_load("directory.yaml"),
    )


def default_db_path() -> Path:
    return Path(os.environ.get("HELPDESK_DB", ROOT / "data" / "helpdesk.db"))
