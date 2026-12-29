import asyncio
import os
from aiohttp import web
import discord
from discord.ext import commands
import yt_dlp

intents = discord.Intents.default()
intents.message_content = True
intents.voice_states = True

bot = commands.Bot(command_prefix="!", intents=intents)

YTDL_OPTS = {
    "format": "bestaudio/best",
    "noplaylist": True,
    "quiet": True,
    "default_search": "ytsearch",
    "source_address": "0.0.0.0",
}

FFMPEG_OPTS = {
    "before_options": "-reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5",
    "options": "-vn",
}

ytdl = yt_dlp.YoutubeDL(YTDL_OPTS)
queues: dict[int, list[dict]] = {}


async def extract_track(query: str) -> dict | None:
    loop = asyncio.get_running_loop()
    target = query if query.startswith(("http://", "https://")) else f"ytsearch:{query}"
    data = await loop.run_in_executor(None, lambda: ytdl.extract_info(target, download=False))
    if not data:
        return None
    entry = data["entries"][0] if "entries" in data else data
    if not entry:
        return None
    return {
        "title": entry.get("title", "Unknown"),
        "url": entry.get("url"),
        "webpage_url": entry.get("webpage_url"),
    }


async def play_next(ctx: commands.Context):
    guild_id = ctx.guild.id
    queue = queues.get(guild_id, [])
    vc = ctx.voice_client
    if not vc or not vc.is_connected() or not queue:
        return

    track = queue.pop(0)
    source = discord.FFmpegPCMAudio(track["url"], **FFMPEG_OPTS)

    def after_play(error):
        if error:
            print(f"Playback error: {error}")
        fut = asyncio.run_coroutine_threadsafe(play_next(ctx), bot.loop)
        try:
            fut.result()
        except Exception as exc:
            print(f"Queue error: {exc}")

    vc.play(source, after=after_play)
    await ctx.send(f"Now playing: **{track['title']}**")


@bot.command(name="ش")
async def play_cmd(ctx: commands.Context, *, query: str):
    if not ctx.author.voice or not ctx.author.voice.channel:
        await ctx.send("ادخل روم صوتي أولاً.")
        return

    channel = ctx.author.voice.channel
    vc = ctx.voice_client
    if not vc:
        vc = await channel.connect()
    elif vc.channel != channel:
        await vc.move_to(channel)

    track = await extract_track(query)
    if not track or not track.get("url"):
        await ctx.send("تعذر جلب المقطع.")
        return

    guild_id = ctx.guild.id
    queues.setdefault(guild_id, []).append(track)

    if not vc.is_playing() and not vc.is_paused():
        await play_next(ctx)
    else:
        await ctx.send(f"Queued: **{track['title']}**")


@bot.command(name="توقيف")
async def stop_cmd(ctx: commands.Context):
    queues[ctx.guild.id] = []
    vc = ctx.voice_client
    if vc and vc.is_connected():
        await vc.disconnect()
        await ctx.send("Stopped and disconnected.")


async def health_server():
    app = web.Application()
    app.router.add_get("/", lambda req: web.Response(text="OK"))
    runner = web.AppRunner(app)
    await runner.setup()
    port = int(os.getenv("PORT", "10000"))
    site = web.TCPSite(runner, "0.0.0.0", port)
    await site.start()


@bot.event
async def on_ready():
    print(f"Logged in as {bot.user}")


async def main():
    token = os.getenv("DISCORD_TOKEN")
    if not token:
        raise RuntimeError("DISCORD_TOKEN is missing")
    await health_server()
    async with bot:
        await bot.start(token)


if __name__ == "__main__":
    asyncio.run(main())
