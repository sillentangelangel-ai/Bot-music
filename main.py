import asyncio
import json
import os
import re
import shutil
from urllib.parse import quote
from aiohttp import web
import discord
from discord.ext import commands

PREFIX = "!"
YT_DLP_TIMEOUT = 30


def load_tokens() -> list[str]:
    raw = os.environ.get("MUSIC_TOKENS", "")
    return [t.strip() for t in raw.split(",") if t.strip()]


def get_ffmpeg_executable() -> str:
    env_path = os.environ.get("FFMPEG_PATH", "").strip()
    if env_path and os.path.exists(env_path):
        return env_path
    system_ffmpeg = shutil.which("ffmpeg")
    if system_ffmpeg:
        return system_ffmpeg
    try:
        import imageio_ffmpeg  # type: ignore

        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return "ffmpeg"


def pick_bot(
    bots: list[commands.Bot], ctx: commands.Context, raw: str | None
) -> tuple[commands.Bot | None, str]:
    text = (raw or "").strip()

    if ctx.message.mentions:
        target_id = ctx.message.mentions[0].id
        rest = re.sub(r"<@!?\d+>", "", text, count=1).strip()
        for b in bots:
            if b.user and b.user.id == target_id:
                return b, rest
        return bots[0], rest

    m = re.match(r"^(\d+)(?:\s+(.*))?$", text)
    if m:
        idx = int(m.group(1)) - 1
        rest = (m.group(2) or "").strip()
        if 0 <= idx < len(bots):
            return bots[idx], rest

    vc_id = (
        ctx.author.voice.channel.id
        if ctx.author and ctx.author.voice and ctx.author.voice.channel
        else None
    )
    if vc_id:
        for b in bots:
            if any(c.channel and c.channel.id == vc_id for c in b.voice_clients):
                return b, text
    return bots[0], text


async def fetch_spotify_title(url: str) -> str | None:
    oembed_url = f"https://open.spotify.com/oembed?url={quote(url, safe='')}"
    try:
        proc = await asyncio.create_subprocess_exec(
            "curl",
            "-fsSL",
            "--max-time",
            "8",
            oembed_url,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=10)
        data = json.loads(out.decode("utf-8", errors="ignore"))
        title = (data.get("title") or "").strip()
        return title or None
    except Exception:
        return None


async def run_yt_dlp(
    target: str, extra_args: list[str] | None = None
) -> tuple[str, str] | None:
    cmd = [
        "yt-dlp",
        "-f",
        "bestaudio[ext=m4a]/bestaudio[protocol^=http]/bestaudio/best",
        "--no-playlist",
        "--no-warnings",
        "--user-agent",
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
        "--print",
        "%(title)s\n%(url)s",
    ]
    if extra_args:
        cmd.extend(extra_args)
    cmd.append(target)

    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout=YT_DLP_TIMEOUT)
    except asyncio.TimeoutError:
        proc.kill()
        return None

    lines = [
        x.strip()
        for x in out.decode("utf-8", errors="ignore").splitlines()
        if x.strip()
    ]
    if len(lines) >= 2 and lines[1].startswith("http"):
        return lines[0], lines[1]

    err_text = err.decode("utf-8", errors="ignore").strip()
    if err_text:
        print(f"YT-DLP ERR ({target}): {err_text[-300:]}")
    return None


async def resolve_audio(query: str) -> tuple[str, str]:
    cleaned = query.strip()

    if "open.spotify.com" in cleaned:
        spotify_title = await fetch_spotify_title(cleaned)
        cleaned = (
            spotify_title
            or cleaned.split("?")[0].rstrip("/").split("/")[-1].replace("-", " ")
        )

    if re.match(r"^https?://", cleaned):
        res = await run_yt_dlp(cleaned)
        if res:
            return res
        raise RuntimeError("تعذر استخراج الصوت من الرابط المباشر.")

    sc_res = await run_yt_dlp(f"scsearch1:{cleaned}")
    if sc_res:
        return sc_res

    yt_res = await run_yt_dlp(
        f"ytsearch1:{cleaned}",
        extra_args=["--extractor-args", "youtube:player_client=android,web"],
    )
    if yt_res:
        return yt_res

    raise RuntimeError("تعذر جلب الصوت من SoundCloud أو YouTube.")


def create_router(bots: list[commands.Bot]) -> commands.Bot:
    intents = discord.Intents.default()
    intents.message_content = True
    intents.voice_states = True

    router = commands.Bot(command_prefix=PREFIX, intents=intents)
    ffmpeg_exe = get_ffmpeg_executable()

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
        print(
            f"Router ready: {router.user} ({router.user.id}) | ffmpeg={ffmpeg_exe}"
        )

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

        before_opts = (
            "-nostdin -reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5"
        )
        ffmpeg_args = "-vn"

        print(f"PLAY URL ({bot.user}): {url}")
        print(f"FFMPEG EXE: {ffmpeg_exe} | EXISTS: {os.path.exists(ffmpeg_exe)}")

        def after_play(err: Exception | None) -> None:
            print(f"AFTER PLAY ({bot.user}): err={err!r}")
            if err:
                asyncio.run_coroutine_threadsafe(
                    ctx.send(f"انقطع الصوت: `{err}`"), bot.loop
                )

        try:
            pcm = discord.FFmpegPCMAudio(
                url,
                executable=ffmpeg_exe,
                before_options=before_opts,
                options=ffmpeg_args,
            )
            source = discord.PCMVolumeTransformer(pcm, volume=1.0)
            vc.play(source, after=after_play)
        except Exception as e:
            print(f"FFMPEG LAUNCH ERR: {type(e).__name__}: {e}")
            await ctx.send(f"خطأ في تشغيل FFmpeg: `{e}`")
            return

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
