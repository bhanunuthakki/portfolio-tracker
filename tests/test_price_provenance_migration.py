from __future__ import annotations

from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect

from portfolio_tracker.config import get_settings


def _config(database_path: Path, monkeypatch) -> Config:
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{database_path.as_posix()}")
    get_settings.cache_clear()
    return Config(str(Path(__file__).parents[1] / "alembic.ini"))


def test_clean_database_upgrade_has_price_provenance_columns(tmp_path, monkeypatch):
    database_path = tmp_path / "clean.db"
    config = _config(database_path, monkeypatch)

    command.upgrade(config, "head")

    engine = create_engine(f"sqlite:///{database_path.as_posix()}")
    columns = {column["name"]: column for column in inspect(engine).get_columns("prices")}
    assert columns["source"]["nullable"] is False
    assert columns["adjustment_basis"]["nullable"] is False
    constraints = {
        constraint["name"] for constraint in inspect(engine).get_check_constraints("prices")
    }
    assert constraints == {"ck_prices_adjustment_basis", "ck_prices_source"}
    engine.dispose()
    get_settings.cache_clear()
