
import os
import asyncio
import sqlite3
import threading
from datetime import datetime, timezone

import discord
from discord.ext import commands
from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse
from fastapi.middleware.cors import CORSMiddleware
import uvicorn

BOT_TOKEN = os.getenv("DISCORD_TOKEN") or os.getenv("DISCORD_BOT_TOKEN", "")
CHANNEL_ID = int(os.getenv("DISCORD_CHANNEL_ID", "0"))
DB_PATH = os.getenv("DB_PATH", "requests.db")

db = sqlite3.connect(DB_PATH, check_same_thread=False)
db.row_factory = sqlite3.Row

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
db.commit()

def save_message(message):
    if message.author.bot:
        return
    if CHANNEL_ID and message.channel.id != CHANNEL_ID:
        return

    now = datetime.now(timezone.utc).isoformat()

    db.execute("""
      INSERT INTO requests(message_id, channel_id, author, content,
      message_url, created_at, updated_at)
      VALUES (?, ?, ?, ?, ?, ?, ?)
      ON CONFLICT(message_id) DO UPDATE SET
        author=excluded.author,
        content=excluded.content,
        message_url=excluded.message_url,
        updated_at=excluded.updated_at
    """, (
        str(message.id), str(message.channel.id),
        message.author.display_name,
        message.content or "[本文なし（画像・添付ファイル等）]",
        message.jump_url,
        message.created_at.isoformat(), now
    ))
    db.commit()

intents = discord.Intents.default()
intents.message_content = True
bot = commands.Bot(command_prefix="!", intents=intents)

@bot.event
async def on_ready():
    print(f"Discord bot connected: {bot.user}")

@bot.event
async def on_message(message):
    save_message(message)
    await bot.process_commands(message)

@bot.event
async def on_message_edit(before, after):
    if before.content != after.content:
        save_message(after)

@bot.event
async def on_raw_message_delete(payload):
    pass

app = FastAPI(title="Discord Request Gacha")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"]
)

@app.get("/", response_class=HTMLResponse)
def home():
    return open("index.html", encoding="utf-8").read()

@app.get("/api/requests")
def list_requests():
    rows = db.execute(
        "SELECT * FROM requests ORDER BY created_at DESC"
    ).fetchall()
    return [dict(r) for r in rows]

@app.get("/api/stats")
def stats():
    total = db.execute(
        "SELECT COUNT(*) FROM requests"
    ).fetchone()[0]
    return {"total": total}

@app.post("/api/backfill/{channel_id}")
async def backfill(channel_id: int):
    if not bot.is_ready():
        raise HTTPException(503, "Bot is not connected")

    channel = bot.get_channel(channel_id)
    if channel is None:
        try:
            channel = await bot.fetch_channel(channel_id)
        except Exception as e:
            raise HTTPException(400, str(e))

    count = 0
    async for message in channel.history(limit=None, oldest_first=True):
        if not message.author.bot:
            save_message(message)
            count += 1

    return {"imported": count}

@app.get("/health")
def health():
    return {
        "ok": True,
        "bot_connected": bot.is_ready(),
        "channel_id": CHANNEL_ID
    }

def start_web():
    uvicorn.run(
        app,
        host="0.0.0.0",
        port=int(os.getenv("PORT", "8000"))
    )

if __name__ == "__main__":
    if not BOT_TOKEN:
        raise RuntimeError("Discord bot token is missing")

    threading.Thread(target=start_web, daemon=True).start()
    bot.run(BOT_TOKEN)
