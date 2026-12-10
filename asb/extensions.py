"""Расширения Flask (единый объект SQLAlchemy для фабрики приложения)."""

from __future__ import annotations

from flask_sqlalchemy import SQLAlchemy

db = SQLAlchemy()
