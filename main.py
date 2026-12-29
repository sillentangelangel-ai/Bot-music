import asyncio
import os
from aiohttp import web
import discord
from discord.ext import commands

PREFIX = "!"
PORT = int(os.getenv("PORT", "10000"))


def parse_tokens() -> list[str]:
    raw = os.getenv("MUSIC_TOKENS") or os.getenv("DISCORD_TOKEN") or ""
    tokens = []
    for part in raw.replace("\n", ",").split(","):
        token = part.strip()
        if token:
            tokens.append(token)
    return tokens


async def start_health_server() -> None:
    app = web.Application()

    async def health(_request: web.Request) -> web.Response:
        return web.Response(text="OK")

    app.router.add_get("/", health)
    app.router.add_get("/health", health)

    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", PORT)
    await site.start()
    print(f"Health server listening on {PORT}")


def build_bot(index: int) -> commands.Bot:
    intents = discord.Intents.default()
    intents.message_content = True
    intents.voice_states = True

    bot = commands.Bot(command_prefix=PREFIX, intents=intents)

    @bot.event
    async def on_ready():
        print(f"[Bot {index + 1}] Logged in as {bot.user}")

    @bot.command(name="دخول")
    async def join_cmd(ctx: commands.Context, member: discord.Member | None = None):
        if member and member.id != bot.user.id:
            return
        if not ctx.author.voice or not ctx.author.voice.channel:
            await ctx.reply("ادخل روم صوتي أولاً.")
            return
        channel = ctx.author.voice.channel
        if ctx.voice_client:
            await ctx.voice_client.move_to(channel)
        else:
            await channel.connect()
        await ctx.reply(f"دخلت الروم: **{channel.name}**")

    @bot.command(name="توقيف")
    async def stop_cmd(ctx: commands.Context):
        if not ctx.voice_client:
            return
        user_vc = ctx.author.voice.channel if ctx.author.voice else None
        if user_vc and ctx.voice_client.channel != user_vc:
            return
        if ctx.voice_client.is_playing():
            ctx.voice_client.stop()
        await ctx.voice_client.disconnect()
        await ctx.reply("تم الإيقاف والخروج من الروم.")

    return bot


async def run_all() -> None:
    tokens = parse_tokens()
    if not tokens:
        raise RuntimeError("MUSIC_TOKENS (or DISCORD_TOKEN) is missing")

    await start_health_server()

    tasks = []
    for idx, token in enumerate(tokens):
        bot = build_bot(idx)
        tasks.append(asyncio.create_task(bot.start(token)))

    await asyncio.gather(*tasks)


if __name__ == "__main__":
    asyncio.run(run_all())
