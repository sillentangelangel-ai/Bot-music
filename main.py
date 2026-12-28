import asyncio
import os
import re
from collections import deque
from dataclasses import dataclass, field
from aiohttp import web
import discord
from discord.ext import commands

PREFIX = "!"
LOGIN_DELAY_SECONDS = 2.5
YT_DLP_TIMEOUT = 25


@dataclass
class RoomSession:
    bot_index: int
    queue: deque[str] = field(default_factory=deque)
    current: str | None = None


def load_tokens() -> list[str]:
    raw = os.environ.get("MUSIC_TOKENS", "")
    return [t.strip() for t in raw.split(",") if t.strip()]


def is_url(text: str) -> bool:
    return bool(re.match(r"^https?://", text.strip()))


async def resolve_audio_query(query: str) -> tuple[str, str]:
    cleaned = query.strip()
    if "open.spotify.com" in cleaned:
        slug = cleaned.split("?")[0].rstrip("/").split("/")[-1]
        search_query = f"ytsearch1:{slug.replace('-', ' ')} audio"
    elif is_url(cleaned):
        search_query = cleaned
    else:
        search_query = f"ytsearch1:{cleaned}"

    proc = await asyncio.create_subprocess_exec(
        "yt-dlp",
        "-f",
        "bestaudio/best",
        "--no-playlist",
        "--print",
        "%(title)s\n%(url)s",
        search_query,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=YT_DLP_TIMEOUT)
    except asyncio.TimeoutError:
        proc.kill()
        raise RuntimeError("انتهت مهلة البحث عن المقطع.")

    lines = [
        line.strip()
        for line in stdout.decode("utf-8", errors="ignore").splitlines()
        if line.strip()
    ]
    if len(lines) < 2:
        raise RuntimeError("تعذر استخراج رابط الصوت للمقطع المطلوب.")
    return lines[0], lines[1]


class MusicPool:
    def __init__(self) -> None:
        self.bots: list[commands.Bot] = []
        self.sessions: dict[int, RoomSession] = {}  # channel_id -> RoomSession
        self.lock = asyncio.Lock()

    def get_free_bot_index(self) -> int | None:
        used = {s.bot_index for s in self.sessions.values()}
        for idx, bot in enumerate(self.bots):
            if bot.is_ready() and idx not in used:
                return idx
        return None

    def release_channel(self, channel_id: int) -> None:
        self.sessions.pop(channel_id, None)


pool = MusicPool()


async def play_next(
    bot: commands.Bot,
    bot_index: int,
    channel_id: int,
    text_channel: discord.abc.Messageable,
) -> None:
    session = pool.sessions.get(channel_id)
    if not session:
        return

    vc = next(
        (client for client in bot.voice_clients if client.channel and client.channel.id == channel_id),
        None,
    )
    if not vc or not vc.is_connected():
        pool.release_channel(channel_id)
        return

    if not session.queue:
        session.current = None
        await text_channel.send(f"انتهت قائمة التشغيل في **Music #{bot_index + 1:02d}**.")
        return

    query = session.queue.popleft()
    try:
        title, stream_url = await resolve_audio_query(query)
    except Exception as exc:
        await text_channel.send(f"تعذر تشغيل `{query}`: {exc}")
        await play_next(bot, bot_index, channel_id, text_channel)
        return

    session.current = title
    ffmpeg_opts = {
        "before_options": "-reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5",
        "options": "-vn",
    }
    source = discord.FFmpegPCMAudio(stream_url, **ffmpeg_opts)

    def after_playing(error: Exception | None) -> None:
        if error:
            print(f"[Music #{bot_index + 1}] خطأ أثناء البث: {error}")
        fut = asyncio.run_coroutine_threadsafe(
            play_next(bot, bot_index, channel_id, text_channel),
            bot.loop,
        )
        try:
            fut.result(timeout=5)
        except Exception:
            pass

    vc.play(source, after=after_playing)
    await text_channel.send(f"جاري التشغيل عبر **Music #{bot_index + 1:02d}**: **{title}**")


def create_bot(bot_index: int, is_router: bool) -> commands.Bot:
    intents = discord.Intents.default()
    intents.message_content = True
    intents.voice_states = True

    bot = commands.Bot(command_prefix=PREFIX, intents=intents)

    @bot.event
    async def on_ready() -> None:
        role = "Router" if is_router else "Worker"
        print(f"[Music #{bot_index + 1:02d} | {role}] متصل كـ {bot.user}")

    if not is_router:
        return bot

    @bot.command(name="ش")
    async def cmd_play(ctx: commands.Context, *, query: str | None = None) -> None:
        if not ctx.guild or not isinstance(ctx.author, discord.Member):
            return
        if not ctx.author.voice or not ctx.author.voice.channel:
            await ctx.send("ادخل روم صوتي أولاً ثم اكتب `!ش اسم الأغنية أو الرابط`.")
            return
        if not query:
            await ctx.send("اكتب اسم الأغنية أو الرابط بعد `!ش`.")
            return

        voice_channel = ctx.author.voice.channel
        async with pool.lock:
            session = pool.sessions.get(voice_channel.id)
            if session is None:
                chosen_idx = pool.get_free_bot_index()
                if chosen_idx is None:
                    await ctx.send("كل بوتات الميوزك مشغولة حالياً.")
                    return

                worker = pool.bots[chosen_idx]
                target_guild = worker.get_guild(ctx.guild.id)
                target_channel = target_guild.get_channel(voice_channel.id) if target_guild else None
                if not isinstance(target_channel, discord.VoiceChannel):
                    await ctx.send(f"**Music #{chosen_idx + 1:02d}** غير موجود في هذا السيرفر أو الروم.")
                    return

                vc = next((c for c in worker.voice_clients if c.guild.id == ctx.guild.id), None)
                if vc and vc.is_connected():
                    await vc.move_to(target_channel)
                else:
                    await target_channel.connect()

                session = RoomSession(bot_index=chosen_idx)
                pool.sessions[voice_channel.id] = session
                await ctx.send(f"دخل **Music #{chosen_idx + 1:02d}** إلى الروم **{voice_channel.name}**.")

            session.queue.append(query)
            worker = pool.bots[session.bot_index]
            vc = next(
                (c for c in worker.voice_clients if c.channel and c.channel.id == voice_channel.id),
                None,
            )
            if vc and not vc.is_playing() and not vc.is_paused():
                await play_next(worker, session.bot_index, voice_channel.id, ctx.channel)
            else:
                await ctx.send(f"تمت إضافة المقطع إلى قائمة **Music #{session.bot_index + 1:02d}**.")

    @bot.command(name="توقيف")
    async def cmd_stop(ctx: commands.Context) -> None:
        if not ctx.guild or not isinstance(ctx.author, discord.Member):
            return
        if not ctx.author.voice or not ctx.author.voice.channel:
            await ctx.send("ادخل الروم الصوتي الذي يعمل فيه البوت لإيقافه.")
            return

        voice_channel = ctx.author.voice.channel
        async with pool.lock:
            session = pool.sessions.get(voice_channel.id)
            if not session:
                await ctx.send("لا يوجد بوت ميوزك نشط في هذا الروم.")
                return

            worker = pool.bots[session.bot_index]
            vc = next(
                (c for c in worker.voice_clients if c.channel and c.channel.id == voice_channel.id),
                None,
            )
            session.queue.clear()
            session.current = None
            if vc:
                vc.stop()
                await vc.disconnect(force=True)
            pool.release_channel(voice_channel.id)
            await ctx.send(f"تم إيقاف وفصل **Music #{session.bot_index + 1:02d}** من **{voice_channel.name}**.")

    return bot


async def start_health_server() -> None:
    app = web.Application()

    async def health(request: web.Request) -> web.Response:
        return web.Response(text="OK")

    app.router.add_get("/", health)
    app.router.add_get("/health", health)

    runner = web.AppRunner(app)
    await runner.setup()
    port = int(os.environ.get("PORT", "10000"))
    site = web.TCPSite(runner, "0.0.0.0", port)
    await site.start()
    print(f"Health server running on port {port}")


async def main() -> None:
    tokens = load_tokens()
    if not tokens:
        raise RuntimeError("ضع التوكنات في متغير البيئة MUSIC_TOKENS مفصولة بفاصلة.")

    asyncio.create_task(start_health_server())

    tasks: list[asyncio.Task] = []
    for idx, token in enumerate(tokens):
        bot = create_bot(idx, is_router=(idx == 0))
        pool.bots.append(bot)
        tasks.append(asyncio.create_task(bot.start(token)))
        print(f"تشغيل Music #{idx + 1:02d}...")
        await asyncio.sleep(LOGIN_DELAY_SECONDS)

    await asyncio.gather(*tasks)


if __name__ == "__main__":
    asyncio.run(main())
