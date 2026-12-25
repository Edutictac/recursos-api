"""Taules de favorits, valoracions, avisos i propostes, i les seues dades inicials."""

import json
import os
import sqlite3
from collections.abc import Callable
from pathlib import Path


def init_db(get_conn: Callable[[], sqlite3.Connection], seed_path: Path) -> None:
    with get_conn() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS rating_summary (
                game_key TEXT PRIMARY KEY,
                sum INTEGER NOT NULL DEFAULT 0,
                count INTEGER NOT NULL DEFAULT 0,
                avg REAL NOT NULL DEFAULT 0,
                updated_at TEXT
            );
            CREATE TABLE IF NOT EXISTS broken_reports (
                game_key TEXT PRIMARY KEY,
                count INTEGER NOT NULL DEFAULT 0,
                admin_reported INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT
            );
            CREATE TABLE IF NOT EXISTS submissions (
                id TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                url TEXT NOT NULL,
                notes TEXT DEFAULT '',
                area TEXT DEFAULT 'General',
                language TEXT DEFAULT '',
                submitted_by TEXT DEFAULT '',
                created_at TEXT
            );
            CREATE TABLE IF NOT EXISTS favorites (
                user_id TEXT NOT NULL,
                game_key TEXT NOT NULL,
                created_at TEXT,
                PRIMARY KEY (user_id, game_key)
            );
            CREATE TABLE IF NOT EXISTS ratings (
                user_id TEXT NOT NULL,
                game_key TEXT NOT NULL,
                value INTEGER NOT NULL,
                updated_at TEXT,
                PRIMARY KEY (user_id, game_key)
            );
            CREATE TABLE IF NOT EXISTS reports (
                user_id TEXT NOT NULL,
                game_key TEXT NOT NULL,
                reported_at TEXT,
                PRIMARY KEY (user_id, game_key)
            );
            """
        )
        _seed(conn, seed_path)


def _seed(conn: sqlite3.Connection, seed_path: Path) -> None:
    # Existing public installations must not restore demonstration entries during updates.
    if os.environ.get("RECURSOS_SEED", "1") == "0":
        return
    if not seed_path.exists():
        return
    data = json.loads(seed_path.read_text(encoding="utf-8"))

    for row in data.get("rating_summary", []):
        conn.execute(
            "INSERT OR IGNORE INTO rating_summary (game_key, sum, count, avg) VALUES (?, ?, ?, ?)",
            (row["game_key"], row.get("sum", 0), row.get("count", 0), row.get("avg", 0)),
        )
    for row in data.get("broken_reports", []):
        conn.execute(
            "INSERT OR IGNORE INTO broken_reports (game_key, count, admin_reported) VALUES (?, ?, ?)",
            (row["game_key"], row.get("count", 0), 1 if row.get("admin_reported") else 0),
        )
    for row in data.get("submissions", []):
        conn.execute(
            "INSERT OR IGNORE INTO submissions (id, title, url, notes, area, language, submitted_by) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                row["id"],
                row.get("title", ""),
                row.get("url", ""),
                row.get("notes", ""),
                row.get("area", "General"),
                row.get("language", ""),
                row.get("submitted_by", ""),
            ),
        )
