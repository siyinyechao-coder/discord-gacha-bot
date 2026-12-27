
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

        # 未抽選の投稿を優先
        unseen_bonus = 2.0 if draw_count == 0 else 1.0

        # 抽選回数が多いほど少し出にくくする
        repeat_penalty = 1 / (1 + draw_count * 0.5)

        weight = age_weight * unseen_bonus * repeat_penalty
        weights.append(weight)

    return random.choices(rows, weights=weights, k=1)[0]


def get_active_passes(user_id):
    now = datetime.now(timezone.utc).isoformat()

    with db_lock:
        rows = db.execute("""
            SELECT message_id FROM user_passes
            WHERE user_id = ? AND expires_at > ?
        """, (str(user_id), now)).fetchall()

    return {row["message_id"] for row in rows}


def record_draw(message_id):
    now = datetime.now(timezone.utc).isoformat()

    with db_lock:
        db.execute("""
            UPDATE requests
            SET draw_count = COALESCE(draw_count, 0) + 1,
                last_drawn_at = ?
            WHERE message_id = ?
        """, (now, str(message_id)))
        db.commit()


# -------------------------
# パスボタン
# -------------------------

class PassView(discord.ui.View):

    def __init__(self, message_id, user_id):
        super().__init__(timeout=900)
        self.message_id = str(message_id)
        self.user_id = int(user_id)

    @discord.ui.button(
        label="このお題をパス（7日間）",
        style=discord.ButtonStyle.secondary,
        emoji="⏭️"
    )
    async def pass_button(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button
    ):
        if interaction.user.id != self.user_id:
            await interaction.response.send_message(
                "このボタンは抽選した本人だけが使えます。",
                ephemeral=True
            )
            return

        expires = (
            datetime.now(timezone.utc) + timedelta(days=7)
        ).isoformat()

        with db_lock:
            db.execute("""
                INSERT INTO user_passes (
                    user_id, message_id, expires_at
                )
                VALUES (?, ?, ?)

                ON CONFLICT(user_id, message_id)
                DO UPDATE SET expires_at=excluded.expires_at
            """, (
                str(self.user_id),
                self.message_id,
                expires
            ))
            db.commit()

        await interaction.response.edit_message(
            content="⏭️ このお題をパスしました。7日後に再び抽選対象になります。",
            embeds=[],
            view=None
        )


# -------------------------
# Discord Bot
# -------------------------

intents = discord.Intents.default()
intents.message_content = True

bot = commands.Bot(
    command_prefix="!",
    intents=intents
)

synced = False


@bot.event
async def on_ready():
    global synced

    print(f"Bot connected: {bot.user}")

    if not synced:
        try:
            await bot.tree.sync()
            synced = True
            print("Slash commands synced.")
        except Exception as error:
            print(f"Command sync error: {error}")


@bot.event
async def on_message(message):
    if message.guild:
        target = get_target_channel(message.guild.id)

        if target == message.channel.id:
            save_message(message)

    await bot.process_commands(message)


@bot.event
async def on_message_edit(before, after):
    if after.guild:
        target = get_target_channel(after.guild.id)

        if target == after.channel.id:
            save_message(after)


# -------------------------
# 管理者用チャンネル設定
# -------------------------

@bot.tree.command(
    name="setchannel",
    description="このチャンネルを抽選対象に設定します"
)
@app_commands.default_permissions(administrator=True)
async def setchannel(interaction: discord.Interaction):

    if interaction.guild is None:
        await interaction.response.send_message(
            "サーバー内で実行してください。",
            ephemeral=True
        )
        return

    if not interaction.user.guild_permissions.administrator:
        await interaction.response.send_message(
            "管理者だけが設定できます。",
            ephemeral=True
        )
        return

    channel = interaction.channel

    if not hasattr(channel, "history"):
        await interaction.response.send_message(
            "このチャンネルでは設定できません。",
            ephemeral=True
        )
        return

    await interaction.response.defer(ephemeral=True)

    with db_lock:
        db.execute("""
            INSERT INTO settings (guild_id, channel_id)
            VALUES (?, ?)
            ON CONFLICT(guild_id)
            DO UPDATE SET channel_id=excluded.channel_id
        """, (
            str(interaction.guild.id),
            str(channel.id)
        ))
        db.commit()

    count = 0

    try:
        async for message in channel.history(
            limit=None,
            oldest_first=True
        ):
            if not message.author.bot:
                save_message(message)
                count += 1

        await interaction.followup.send(
            f"抽選対象を {channel.mention} に設定しました！\n"
            f"過去の投稿を {count} 件取り込みました。",
            ephemeral=True
        )

    except discord.Forbidden:
        await interaction.followup.send(
            "投稿履歴を読み取れませんでした。"
            "Botに「メッセージ履歴を読む」権限が必要です。",
            ephemeral=True
        )

    except Exception as error:
        await interaction.followup.send(
            f"設定は保存しましたが、履歴の取得中にエラーが発生しました。\n{error}",
            ephemeral=True
        )


# -------------------------
# メンバー用抽選
# -------------------------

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

    target = get_target_channel(interaction.guild.id)

    if target is None:
        await interaction.response.send_message(
            "まだ抽選対象チャンネルが設定されていません。",
            ephemeral=True
        )
        return

    passed_ids = get_active_passes(interaction.user.id)

    with db_lock:
        rows = db.execute("""
            SELECT * FROM requests
            WHERE channel_id = ?
            ORDER BY created_at ASC
        """, (str(target),)).fetchall()

    candidates = [
        row for row in rows
        if row["message_id"] not in passed_ids
    ]

    if not candidates:
        await interaction.response.send_message(
            "現在、抽選できるお題がありません。",
            ephemeral=True
        )
        return

    result = weighted_pick(candidates)
    record_draw(result["message_id"])

    embed = discord.Embed(
        title="🎲 抽選結果",
        description=result["content"][:4000],
        color=discord.Color.blue()
    )

    embed.add_field(
        name="投稿者",
        value=result["author"][:256],
        inline=True
    )

    embed.add_field(
        name="元の投稿",
        value=f"[投稿を見る]({result['message_url']})",
        inline=True
    )

    embeds = [embed]

    try:
        images = json.loads(result["attachments"] or "[]")
    except (TypeError, json.JSONDecodeError):
        images = []

    if images:
        image_embed = discord.Embed()
        image_embed.set_image(url=images[0])
        embeds.append(image_embed)

    # 同じキャラクターの別の人の依頼を探す
    character_key = result["character_key"] or ""
    sub_result = None

    if character_key:
        sub_candidates = [
            row for row in rows
            if row["message_id"] != result["message_id"]
            and row["author_id"] != str(interaction.user.id)
            and row["author_id"] != result["author_id"]
            and row["character_key"] == character_key
        ]

        if sub_candidates:
            sub_result = random.choice(sub_candidates)

    if sub_result:
        sub_embed = discord.Embed(
            title="🌟 サブお題（同じキャラクター）",
            description=sub_result["content"][:3000],
            color=discord.Color.gold()
        )

        sub_embed.add_field(
            name="投稿者",
            value=sub_result["author"][:256],
            inline=True
        )

        sub_embed.add_field(
            name="元の投稿",
            value=f"[投稿を見る]({sub_result['message_url']})",
            inline=True
        )

        embeds.append(sub_embed)

        try:
            sub_images = json.loads(
                sub_result["attachments"] or "[]"
            )
        except (TypeError, json.JSONDecodeError):
            sub_images = []

        if sub_images and len(embeds) < 10:
            sub_image_embed = discord.Embed()
            sub_image_embed.set_image(url=sub_images[0])
            embeds.append(sub_image_embed)

    view = PassView(
        result["message_id"],
        interaction.user.id
    )

    await interaction.response.send_message(
        embeds=embeds,
        view=view,
        ephemeral=True
    )


# -------------------------
# Discord Bot起動
# -------------------------

async def start_bot():
    if not BOT_TOKEN:
        print("ERROR: Discord bot token is missing.")
        return

    try:
        await bot.start(BOT_TOKEN)
    except Exception as error:
        print(f"Discord bot start error: {error}")
        raise


# -------------------------
# FastAPI起動管理
# -------------------------

@asynccontextmanager
async def lifespan(app):
    task = asyncio.create_task(start_bot())

    try:
        yield
    finally:
        await bot.close()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


app = FastAPI(
    title="Discord Request Gacha",
    lifespan=lifespan
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"]
)


# -------------------------
# Web画面
# -------------------------

@app.get("/", response_class=HTMLResponse)
def home():
    return open("index.html", encoding="utf-8").read()


@app.get("/api/requests")
def list_requests():
    with db_lock:
        rows = db.execute(
            "SELECT * FROM requests ORDER BY created_at DESC"
        ).fetchall()

    return [dict(row) for row in rows]


@app.get("/api/stats")
def stats():
    with db_lock:
        total = db.execute(
            "SELECT COUNT(*) FROM requests"
        ).fetchone()[0]

    return {"total": total}


@app.get("/health")
def health():
    return {
        "ok": True,
        "bot_connected": bot.is_ready()
    }


# -------------------------
# FadeHostからの起動
# -------------------------

if __name__ == "__main__":
    import uvicorn

    port = int(os.getenv("PORT", "8080"))

    print(f"Starting server on port {port}")

    uvicorn.run(
        app,
        host="0.0.0.0",
        port=port
    )
