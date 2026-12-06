"""Personal Ledger 应用工厂。"""

from __future__ import annotations

from pathlib import Path

from flask import Flask

from .config import build_config
from .db import init_app as init_db
from .web import init_app as init_web


def create_app(overrides: dict | None = None) -> Flask:
    app = Flask(__name__)
    app.config.from_mapping(build_config())
    if overrides:
        app.config.update(overrides)

    _prepare_sqlite_directory(app.config["DATABASE_URL"])
    init_db(app)
    init_web(app)

    from .cli import register as register_cli

    register_cli(app)
    return app


def _prepare_sqlite_directory(url: str) -> None:
    """SQLite 文件所在目录不存在时先建好，避免首次启动报 unable to open database。"""
    if not url.startswith("sqlite:///"):
        return
    raw = url.removeprefix("sqlite:///")
    if raw in {"", ":memory:"}:
        return
    Path(raw).parent.mkdir(parents=True, exist_ok=True)
