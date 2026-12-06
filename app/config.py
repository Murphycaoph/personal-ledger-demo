"""应用配置。

这里只放"启动参数"，不放业务规则。建账日等业务口径最终落在 ledgers 表，
本文件的默认值只用于新建账套与测试环境。
"""

from __future__ import annotations

import os
from datetime import date
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
INSTANCE_DIR = BASE_DIR / "instance"
DEFAULT_DB_PATH = INSTANCE_DIR / "personal_ledger.db"

#: 新建账套的默认建账日（基准月 2026-01）
DEFAULT_OPENING_DATE = date(2026, 1, 1)
#: 默认账套名称
DEFAULT_LEDGER_NAME = "人生台账 · 合成样账"


def database_url() -> str:
    """数据库地址：优先环境变量，其次 instance/ 下的 SQLite 文件。"""
    explicit = os.environ.get("PERSONAL_LEDGER_DATABASE_URL", "").strip()
    if explicit:
        return explicit
    return f"sqlite:///{DEFAULT_DB_PATH.as_posix()}"


def build_config() -> dict:
    return {
        "SECRET_KEY": os.environ.get(
            "PERSONAL_LEDGER_SECRET_KEY", "dev-only-change-me"
        ),
        "DATABASE_URL": database_url(),
        "DEFAULT_LEDGER_NAME": DEFAULT_LEDGER_NAME,
        "DEFAULT_OPENING_DATE": DEFAULT_OPENING_DATE,
        "TEMPLATES_AUTO_RELOAD": True,
        # DeepSeek 接入（可选）：密钥只从环境变量读取，不写库、不写日志
        "DEEPSEEK_API_KEY": os.environ.get("PERSONAL_LEDGER_DEEPSEEK_API_KEY", ""),
        "DEEPSEEK_BASE_URL": os.environ.get(
            "PERSONAL_LEDGER_DEEPSEEK_BASE_URL", "https://api.deepseek.com"
        ),
        "DEEPSEEK_MODEL": os.environ.get(
            "PERSONAL_LEDGER_DEEPSEEK_MODEL", "deepseek-chat"
        ),
        "DEEPSEEK_VISION_MODEL": os.environ.get(
            "PERSONAL_LEDGER_DEEPSEEK_VISION_MODEL", "deepseek-vl2"
        ),
        "DEEPSEEK_TIMEOUT": float(
            os.environ.get("PERSONAL_LEDGER_DEEPSEEK_TIMEOUT", "20")
        ),
    }
