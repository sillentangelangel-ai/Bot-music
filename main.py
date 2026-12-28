import asyncio
import os
import re
from aiohttp import web
import discord
from discord.ext import commands

PREFIX = "!"
YT_DLP_TIMEOUT = 25


def load_tokens() -> list[str]:
    raw = os.environ.get("MUSIC_TOKENS", "")
    return [t.strip() for t in raw.split(",") if t.strip()]


def pick_bot(bots: list[commands.Bot], ctx: commands.Context, raw: str | None) -> tuple[commands.Bot | None, str]:
    text = (raw or "").strip()

    # 1) منشن حقيقي
    if ctx.message.mentions:
        target_id = ctx.message.mentions[0].id
        rest = re.sub(r"<@!?\d+>", "", text, count=1).strip()
        for b in bots:
            if b.user and b.user.id == target_id:
                return b, rest
        return bots[0], rest

    # 2) رقم في البداية (مثل 1 أو 2)
    m = re.match(r"^(\d+)(?:\s+(.*))?$", text)
    if m:
        idx = int(m.group(1)) - 1
        rest = (m.group(2) or "").strip()
        if 0 <= idx < len(bots):
            return bots[idx], rest

    # 3) افتراضي: أول بوت (أو بوت متصل في نفس الروم)
    vc_id = ctx.author.voice.channel.id if ctx.author and ctx.author.voice and ctx.author.voice.channel else None
    if vc_id:
        for b in bots:
            if any(c.channel and c.channel.id == vc_id for c in b.voice_clients):
                return b, text
    return bots[0], text


async def resolve_audio(query: str) -> tuple[str, str]:
    target = query if re.match(r"^https?://", query.strip()) else f"ytsearch1:{query.strip()}"
    proc = await asyncio.create_subprocess_exec(
        "yt-dlp",
        "-f",
        "bestaudio/best",
        "--no-playlist",
        "--print",
        "%(title)s\n%(url)s",
        target,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=YT_DLP_TIMEOUT)
    except asyncio.TimeoutError:
        proc.kill()
        raise RuntimeError("انتهى وقت البحث")
    lines = [x.strip() for x in out.decode("utf-8", errors="ignore").splitlines() if x.strip()]
    if len(lines) < 2:
        raise RuntimeError("ما قدرت أجيب رابط الصوت")
    return lines[0], lines[1]


def create_router(bots: list[commands.Bot]) -> commands.Bot:
    intents = discord.Intents.default()
    intents.message_content = True
    intents.voice_states = True

    router = commands.Bot(command_prefix=PREFIX, intents=intents)

    async def get_voice_chat(ctx: commands.Context) -> discord.VoiceChannel | None:
        if not ctx.guild or not isinstance(ctx.author, discord.Member):
            return None
        vc_state = ctx.author.voice
        if not vc_state or not isinstance(vc_state.channel, discord.VoiceChannel):
            await ctx.send("ادخل روم صوتي أولاً.")
            return None
        if ctx.channel.id != vc_state.channel.id:
            await ctx.send(f"اكتب الأمر داخل شات **{vc_state.channel.name}** فقط.")
            return None
        return vc_state.channel

    async def connect_bot(
        bot: commands.Bot,
        guild_id: int,
        vc_id: int,
        ctx: commands.Context,
    ) -> discord.VoiceClient | None:
        guild = bot.get_guild(guild_id)
        ch = guild.get_channel(vc_id) if guild else None
        if not isinstance(ch, discord.VoiceChannel):
            await ctx.send("ما لقيت الروم الصوتي للبوت.")
            return None
        try:
            vc = next((c for c in bot.voice_clients if c.guild.id == guild_id), None)
            if vc and vc.is_connected():
                if vc.channel.id != vc_id:
                    await vc.move_to(ch)
                return vc
            return await ch.connect(timeout=15.0, reconnect=True)
        except Exception as e:
            print(f"CONNECT ERROR: {type(e).__name__}: {e}")
            await ctx.send(f"فشل الدخول: `{type(e).__name__}: {e}`")
            return None

    @router.event
    async def on_ready() -> None:
        print(f"Router ready: {router.user} ({router.user.id})")

    @router.command(name="دخول")
    async def cmd_join(ctx: commands.Context, *, raw: str | None = None) -> None:
        vc_ch = await get_voice_chat(ctx)
        if not vc_ch:
            return
        bot, _ = pick_bot(bots, ctx, raw)
        if not bot or not bot.is_ready():
            await ctx.send("البوت غير جاهز.")
            return
        vc = await connect_bot(bot, ctx.guild.id, vc_ch.id, ctx)
        if not vc:
            return
        await ctx.send(f"دخل **{bot.user.display_name}**.")

    @router.command(name="ش")
    async def cmd_play(ctx: commands.Context, *, raw: str | None = None) -> None:
        vc_ch = await get_voice_chat(ctx)
        if not vc_ch:
            return
        bot, query = pick_bot(bots, ctx, raw)
        if not query:
            await ctx.send("اكتب اسم الأغنية بعد `!ش`.")
            return
        if not bot or not bot.is_ready():
            await ctx.send("البوت غير جاهز.")
            return
        vc = await connect_bot(bot, ctx.guild.id, vc_ch.id, ctx)
        if not vc:
            return
        try:
            title, url = await resolve_audio(query)
        except Exception as e:
            await ctx.send(f"خطأ: {e}")
            return
        if vc.is_playing() or vc.is_paused():
            vc.stop()
        ffmpeg_opts = {"before_options": "-reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5", "options": "-vn"}
        vc.play(discord.FFmpegPCMAudio(url, **ffmpeg_opts))
        await ctx.send(f"شغّلت **{title}** عبر **{bot.user.display_name}**.")

    @router.command(name="توقيف")
    async def cmd_stop(ctx: commands.Context, *, raw: str | None = None) -> None:
        vc_ch = await get_voice_chat(ctx)
        if not vc_ch:
            return
        bot, _ = pick_bot(bots, ctx, raw)
        if not bot:
            return
        vc = next((c for c in bot.voice_clients if c.guild.id == ctx.guild.id), None)
        if vc and (vc.is_playing() or vc.is_paused()):
            vc.stop()
            await ctx.send(f"تم إيقاف التشغيل في **{bot.user.display_name}**.")
        else:
            await ctx.send("ما فيه صوت شغال.")

    @router.command(name="خروج")
    async def cmd_leave(ctx: commands.Context, *, raw: str | None = None) -> None:
        vc_ch = await get_voice_chat(ctx)
        if not vc_ch:
            return
        bot, _ = pick_bot(bots, ctx, raw)
        if not bot:
            return
        vc = next((c for c in bot.voice_clients if c.guild.id == ctx.guild.id), None)
        if vc and vc.is_connected():
            if vc.is_playing() or vc.is_paused():
                vc.stop()
            await vc.disconnect(force=True)
            await ctx.send(f"طلع **{bot.user.display_name}**.")
        else:
            await ctx.send("البوت مو داخل الروم.")

    return router


def create_worker(idx: int) -> commands.Bot:
    intents = discord.Intents.default()
    intents.voice_states = True
    bot = commands.Bot(command_prefix=PREFIX, intents=intents)

    @bot.event
    async def on_ready() -> None:
        print(f"Worker #{idx + 1} ready: {bot.user} ({bot.user.id})")

    return bot


async def start_health() -> None:
    app = web.Application()
    app.router.add_get("/", lambda r: web.Response(text="OK"))
    app.router.add_get("/health", lambda r: web.Response(text="OK"))
    runner = web.AppRunner(app)
    await runner.setup()
    port = int(os.environ.get("PORT", "10000"))
    await web.TCPSite(runner, "0.0.0.0", port).start()


async def main() -> None:
    tokens = load_tokens()
    if not tokens:
        raise RuntimeError("MUSIC_TOKENS فارغ")

    asyncio.create_task(start_health())

    bots: list[commands.Bot] = []
    tasks: list[asyncio.Task] = []

    router = create_router(bots)
    bots.append(router)

    for i in range(1, len(tokens)):
        bots.append(create_worker(i))

    for i, token in enumerate(tokens):
        tasks.append(asyncio.create_task(bots[i].start(token)))
        await asyncio.sleep(2.0)

    await asyncio.gather(*tasks)


if __name__ == "__main__":
    asyncio.run(main())
