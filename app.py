import os
import re
import json
import random
import sqlite3
import asyncio
import threading
from datetime import datetime, timezone, timedelta
from contextlib import asynccontextmanager

import discord
from discord import app_commands
from discord.ext import commands
from fastapi import FastAPI
from fastapi.responses import HTMLResponse
from fastapi.middleware.cors import CORSMiddleware
from dotenv import load_dotenv

load_dotenv()

BOT_TOKEN = os.getenv("DISCORD_BOT_TOKEN", "")
DB_PATH = os.getenv("DB_PATH", "requests.db")

# -------------------------
# データベース
# -------------------------

db = sqlite3.connect(DB_PATH, check_same_thread=False)
db.row_factory = sqlite3.Row
db_lock = threading.RLock()

db.execute("""
CREATE TABLE IF NOT EXISTS requests (
    message_id TEXT PRIMARY KEY,
    channel_id TEXT NOT NULL,
    author TEXT NOT NULL,
    content TEXT NOT NULL,
    message_url TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
)
""")

def add_column_if_missing(table, column, definition):
    columns = [
        row["name"]
        for row in db.execute(
            f"PRAGMA table_info({table})"
        ).fetchall()
    ]
    if column not in columns:
        db.execute(
            f"ALTER TABLE {table} ADD COLUMN {column} {definition}"
        )

add_column_if_missing("requests", "attachments", "TEXT DEFAULT '[]'")
add_column_if_missing("requests", "author_id", "TEXT DEFAULT ''")
add_column_if_missing("requests", "character_key", "TEXT DEFAULT ''")
add_column_if_missing("requests", "draw_count", "INTEGER DEFAULT 0")
add_column_if_missing("requests", "last_drawn_at", "TEXT DEFAULT ''")

db.execute("""
CREATE TABLE IF NOT EXISTS settings (
    guild_id TEXT PRIMARY KEY,
    channel_id TEXT NOT NULL
)
""")

db.execute("""
CREATE TABLE IF NOT EXISTS user_passes (
    user_id TEXT NOT NULL,
    message_id TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    PRIMARY KEY (user_id, message_id)
)
""")

db.commit()


# -------------------------
# キャラクター名の簡易自動判定
# -------------------------

def get_character_key(content):
    text = content or ""

    # OC・オリジナルキャラクターはサブ対象外
    if re.search(
        r"\bOC\b|オリジナルキャラ|オリジナルキャラクター",
        text,
        re.IGNORECASE
    ):
        return ""

    patterns = [
        r"(?:キャラ名|キャラクター名|描いてほしいキャラ|推し)"
        r"\s*[:：]\s*([^\n、,。.!！?？]{1,40})",

        r"([^\s、,。.!！?？]{1,30})"
        r"(?:を描いて|を描いてください|描いてほしい|描いて欲しい)"
    ]

    for pattern in patterns:
        match = re.search(pattern, text)
        if match:
            name = match.group(1).strip()

            name = re.sub(
                r"(お願いします|お願いします！|ください|希望です)$",
                "",
                name
            ).strip()

            name = re.sub(r"\s+", "", name).lower()

            if len(name) >= 2:
                return name

    return ""


# -------------------------
# チャンネル設定・投稿保存
# -------------------------

def get_target_channel(guild_id):
    with db_lock:
        row = db.execute(
            "SELECT channel_id FROM settings WHERE guild_id = ?",
            (str(guild_id),)
        ).fetchone()

    return int(row["channel_id"]) if row else None


def save_message(message):
    if message.author.bot:
        return

    images = []

    for attachment in message.attachments:
        is_image = (
            (attachment.content_type or "").startswith("image/")
            or attachment.filename.lower().endswith(
                (".png", ".jpg", ".jpeg", ".gif", ".webp")
            )
        )

        if is_image:
            images.append(attachment.url)

    content = message.content or "[本文なし]"
    character_key = get_character_key(content)

    now = datetime.now(timezone.utc).isoformat()

    with db_lock:
        db.execute("""
            INSERT INTO requests (
                message_id, channel_id, author, content,
                message_url, created_at, updated_at,
                attachments, author_id, character_key
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)

            ON CONFLICT(message_id) DO UPDATE SET
                author=excluded.author,
                content=excluded.content,
                message_url=excluded.message_url,
                updated_at=excluded.updated_at,
                attachments=excluded.attachments,
                author_id=excluded.author_id,
                character_key=excluded.character_key
        """, (
            str(message.id),
            str(message.channel.id),
            message.author.display_name,
            content,
            message.jump_url,
            message.created_at.isoformat(),
            now,
            json.dumps(images),
            str(message.author.id),
            character_key
        ))
        db.commit()


# -------------------------
# 抽選確率
# -------------------------

def weighted_pick(rows):
    now = datetime.now(timezone.utc)

    weights = []

    for row in rows:
        try:
            created = datetime.fromisoformat(row["created_at"])
            if created.tzinfo is None:
                created = created.replace(tzinfo=timezone.utc)
            age_days = max(0, (now - created).days)
        except Exception:
            age_days = 0

        draw_count = row["draw_count"] or 0

        # 古い投稿ほど少し有利
        age_weight = 1 + min(age_days, 365) / 30

        # まだ選ばれていない投稿は優先
        if draw_count == 0:
            unseen_bonus = 2.0
        else:
            unseen_bonus = 1.0

        # 過去に選ばれた回数が多いほど少し不利
        repeat_penalty = 1 / (1 + draw_count * 0.5)

        weigh
