
import os
import re
import json
import random
import sqlite3
import asyncio
import threading
import logging

from datetime import datetime, timezone, timedelta
from contextlib import asynccontextmanager

import discord
from discord import app_commands
from discord.ext import commands

from fastapi import FastAPI
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.middleware.cors import CORSMiddleware

from dotenv import load_dotenv


# ==================================================
# 基本設定
# ==================================================

load_dotenv()

BOT_TOKEN = (
    os.getenv("DISCORD_BOT_TOKEN")
    or os.getenv("DISCORD_TOKEN")
    or os.getenv("BOT_TOKEN")
    or os.getenv("TOKEN")
    or ""
)

DB_PATH = os.getenv("DB_PATH", "requests.db")

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("request_gacha")


# ==================================================
# データベース
# ==================================================

db = sqlite3.connect(DB_PATH, check_same_thread=False)
db.row_factory = sqlite3.Row
db_lock = threading.RLock()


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


# ==================================================
# 共通処理
# ==================================================

def utc_now():
    return datetime.now(timezone.utc)


def get_target_channel(guild_id):
    with db_lock:
        row = db.execute(
            "SELECT channel_id FROM settings WHERE guild_id = ?",
            (str(guild_id),)
        ).fetchone()

    return int(row["channel_id"]) if row else None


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


# ==================================================
# 投稿の保存・更新
# ==================================================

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

    now = utc_now().isoformat()

    with db_lock:
        db.execute("""
            INSERT INTO requests (
                message_id,
                channel_id,
                author,
                content,
                message_url,
                created_at,
                updated_at,
                attachments,
                author_id,
                character_key
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)

            ON CONFLICT(message_id) DO UPDATE SET
                author = excluded.author,
                content = excluded.content,
                message_url = excluded.message_url,
                updated_at = excluded.updated_at,
                attachments = excluded.attachments,
                author_id = excluded.author_id,
                character_key = excluded.character_key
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


# ==================================================
# 抽選確率
# ==================================================

def weighted_pick(rows):
    now = utc_now()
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

        # 未抽選の投稿を優先
        unseen_bonus = 2.0 if draw_count == 0 else 1.0

        # 抽選回数が多いほど少し不利
        repeat_penalty = 1 / (1 + draw_count * 0.5)

        weight = age_weight * unseen_bonus * repeat_penalty

        weights.append(max(weight, 0.01))

    return random.choices(
        rows,
        weights=weights,
        k=1
    )[0]


def record_draw(message_id):
    now = utc_now().isoformat()

    with db_lock:
        db.execute("""
            UPDATE requests
            SET draw_count = COALESCE(draw_count, 0) + 1,
                last_drawn_at = ?
            WHERE message_id = ?
        """, (now, str(message_id)))

        db.commit()


# ==================================================
# パス機能
# ==================================================

def add_user_pass(user_id, message_id):
    expires_at = (
        utc_now() + timedelta(days=7)
    ).isoformat()

    with db_lock:
        db.execute("""
            INSERT OR REPLACE INTO user_passes (
                user_id,
                message_id,
                expires_at
            )
            VALUES (?, ?, ?)
        """, (
            str(user_id),
            str(message_id),
            expires_at
        ))

        db.commit()


def get_passed_message_ids(user_id):
    now = utc_now().isoformat()

    with db_lock:
        # 期限切れのパスを削除
        db.execute("""
            DELETE FROM user_passes
            WHERE expires_at <= ?
        """, (now,))

        db.commit()

        rows = db.execute("""
            SELECT message_id
            FROM user_passes
            WHERE user_id = ?
              AND expires_at > ?
        """, (str(user_id), now)).fetchall()

    return {
        row["message_id"]
        for row in rows
    }


# ==================================================
# Discord Bot
# ==================================================

intents = discord.Intents.default()
intents.guilds = True
intents.messages = True
intents.message_content = True

bot = commands.Bot(
    command_prefix="!",
    intents=intents
)


@bot.event
async def on_ready():
    logger.info("Discord bot connected: %s", bot.user)

    try:
        synced = await bot.tree.sync()
        logger.info("Slash commands synced: %s", len(synced))

    except Exception:
        logger.exception("Slash command sync failed")


@bot.event
async def on_message(message):
    if message.guild is None:
        return

    target_channel = get_target_channel(message.guild.id)

    if target_channel != message.channel.id:
        return

    save_message(message)

    await bot.process_commands(message)


@bot.event
async def on_message_edit(before, after):
    if after.guild is None:
        return

    target_channel = get_target_channel(after.guild.id)

    if target_channel != after.channel.id:
        return

    save_message(after)


# ==================================================
# パスボタン
# ==================================================

class PassView(discord.ui.View):

    def __init__(self, message_id, owner_id):
        super().__init__(timeout=600)

        self.message_id = str(message_id)
        self.owner_id = str(owner_id)

    @discord.ui.button(
        label="このリクエストをパス",
        style=discord.ButtonStyle.secondary,
        emoji="⏭️"
    )
    async def pass_button(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button
    ):
        if str(interaction.user.id) != self.owner_id:
            await interaction.response.send_message(
                "このボタンは抽選した本人だけが使えます。",
                ephemeral=True
            )
            return

        add_user_pass(
            interaction.user.id,
            self.message_id
        )

        button.disabled = True
        button.label = "7日間パスしました"

        await interaction.response.edit_message(
            view=self
        )


# ==================================================
# チャンネル設定コマンド
# ==================================================

@bot.tree.command(
    name="setchannel",
    description="このチャンネルを抽選対象に設定します"
)
@app_commands.default_permissions(administrator=True)
@app_commands.checks.has_permissions(administrator=True)
async def setchannel(interaction: discord.Interaction):

    if interaction.guild is None:
        await interaction.response.send_message(
            "サーバー内で実行してください。",
            ephemeral=True
        )
        return

    if not isinstance(
        interaction.channel,
        discord.TextChannel
    ):
        await interaction.response.send_message(
            "テキストチャンネルで実行してください。",
            ephemeral=True
        )
        return

    await interaction.response.defer(ephemeral=True)

    guild_id = str(interaction.guild.id)
    channel_id = str(interaction.channel.id)

    with db_lock:
        db.execute("""
            INSERT OR REPLACE INTO settings (
                guild_id,
                channel_id
            )
            VALUES (?, ?)
        """, (guild_id, channel_id))

        db.commit()

    saved_count = 0

    try:
        async for message in interaction.channel.history(
            limit=None,
            oldest_first=True
        ):
            if message.author.bot:
                continue

            save_message(message)
            saved_count += 1

    except discord.Forbidden:
        await interaction.followup.send(
            "チャンネルの履歴を読み取れませんでした。\n"
            "Botに「メッセージ履歴を読む」権限があるか確認してください。",
            ephemeral=True
        )
        return

    except Exception:
        logger.exception("History import failed")

        await interaction.followup.send(
            "過去の投稿の読み込み中にエラーが発生しました。",
            ephemeral=True
        )
        return

    await interaction.followup.send(
        f"抽選対象チャンネルを設定しました！\n"
        f"過去の投稿を {saved_count} 件読み込みました。",
        ephemeral=True
    )


# ==================================================
# 抽選コマンド
# ==================================================

@bot.tree.command(
    name="gacha",
    description="リクエストを1件抽選します"
)
async def gacha(interaction: discord.Interaction):

    if interaction.guild is None:
        await interaction.response.send_message(
            "サーバー内で実行してください。",
            ephemeral=True
        )
        return

    await interaction.response.defer(ephemeral=True)

    target_channel = get_target_channel(
        interaction.guild.id
    )

    if target_channel is None:
        await interaction.followup.send(
            "まだ抽選対象チャンネルが設定されていません。\n"
            "管理者に /setchannel を実行してもらってください。",
            ephemeral=True
        )
        return

    passed_ids = get_passed_message_ids(
        interaction.user.id
    )

    with db_lock:
        rows = db.execute("""
            SELECT *
            FROM requests
            WHERE channel_id = ?
            ORDER BY created_at ASC
        """, (str(target_channel),)).fetchall()

    candidates = [
        row for row in rows
        if row["message_id"] not in passed_ids
    ]

    if not candidates:
        await interaction.followup.send(
            "現在、抽選できるリクエストがありません。",
            ephemeral=True
        )
        return

    result = weighted_pick(candidates)

    # 抽選回数を全体共通で記録
    record_draw(result["message_id"])

    # メインお題の情報
    embed = discord.Embed(
        title="🎲 リクエスト抽選結果",
        description=result["content"][:4000],
        color=discord.Color.blurple()
    )

    embed.add_field(
        name="依頼者",
        value=result["author"][:100],
        inline=True
    )

    embed.add_field(
        name="投稿",
        value=f"[元の投稿を見る]({result['message_url']})",
        inline=True
    )

    # 添付画像
    try:
        images = json.loads(
            result["attachments"] or "[]"
        )
    except Exception:
        images = []

    if images:
        embed.set_image(url=images[0])

        if len(images) > 1:
            extra_images = "\n".join(
                f"[画像{i + 1}]({url})"
                for i, url in enumerate(images[1:5], start=1)
            )

            embed.add_field(
                name="その他の画像",
                value=extra_images,
                inline=False
            )

    # サブお題
    character_key = result["character_key"] or ""

    if character_key:
        with db_lock:
            sub_rows = db.execute("""
                SELECT *
                FROM requests
                WHERE channel_id = ?
                  AND character_key = ?
                  AND message_id != ?
            """, (
                str(target_channel),
                character_key,
                result["message_id"]
            )).fetchall()

        sub_candidates = [
            row for row in sub_rows
            if row["author_id"] != str(interaction.user.id)
            and row["author_id"] != result["author_id"]
        ]

        if sub_candidates:
            sub = random.choice(sub_candidates)

            embed.add_field(
                name="🎨 サブお題（同じキャラクター）",
                value=(
                    f"{sub['content'][:800]}\n"
                    f"依頼者：{sub['author'][:100]}\n"
                    f"[元の投稿を見る]({sub['message_url']})"
                ),
                inline=False
            )

            try:
                sub_images = json.loads(
                    sub["attachments"] or "[]"
                )
            except Exception:
                sub_images = []

            if sub_images:
                embed.add_field(
                    name="サブお題の画像",
                    value=f"[画像を開く]({sub_images[0]})",
                    inline=False
                )

    view = PassView(
        result["message_id"],
        interaction.user.id
    )

    await interaction.followup.send(
        embed=embed,
        view=view,
        ephemeral=True
    )


# ==================================================
# FastAPI
# ==================================================

@asynccontextmanager
async def lifespan(app):
    bot_task = None

    if BOT_TOKEN:
        bot_task = asyncio.create_task(
            start_bot()
        )
    else:
        logger.error(
            "Bot token is missing. Check FadeHost environment variables."
        )

    yield

    if bot_task:
        await bot.close()

        bot_task.cancel()

        await asyncio.gather(
            bot_task,
            return_exceptions=True
        )

    with db_lock:
        db.close()


async def start_bot():
    try:
        await bot.start(BOT_TOKEN)

    except asyncio.CancelledError:
        raise

    except Exception:
        logger.exception("Discord bot stopped with an error")


app = FastAPI(lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"]
)


@app.get("/", response_class=HTMLResponse)
async def home():
    return """
    <html>
        <head>
            <meta charset="utf-8">
            <title>リクエスト抽選Bot</title>
        </head>
        <body>
            <h1>🎲 リクエスト抽選Bot</h1>
            <p>Bot is running.</p>
            <p>抽選はDiscord内の /gacha から実行できます。</p>
        </body>
    </html>
    """


@app.get("/health")
async def health():
    return {
        "status": "ok",
        "bot_connected": bot.is_ready()
    }


@app.get("/api/requests")
async def api_requests():
    with db_lock:
        rows = db.execute("""
            SELECT *
            FROM requests
            ORDER BY created_at DESC
        """).fetchall()

    return JSONResponse([
        dict(row) for row in rows
    ])


@app.get("/api/stats")
async def api_stats():
    with db_lock:
        total = db.execute("""
            SELECT COUNT(*) AS count
            FROM requests
        """).fetchone()["count"]

        drawn = db.execute("""
            SELECT COUNT(*) AS count
            FROM requests
            WHERE COALESCE(draw_count, 0) > 0
        """).fetchone()["count"]

    return {
        "total_requests": total,
        "drawn_requests": drawn
    }


# ==================================================
# 起動処理
# ==================================================

if __name__ == "__main__":
    import uvicorn

    uvicorn.run(
        app,
        host="0.0.0.0",
        port=int(os.getenv("PORT", "8080"))
    )
