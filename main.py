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
MAX_INDEXED_BOTS = 20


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

    def release_sessions_for_bot(self, bot_index: int) -> None:
        to_remove = [ch_id for ch_id, sess in self.sessions.items() if sess.bot_index == bot_index]
        for ch_id in to_remove:
            self.sessions.pop(ch_id, None)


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

    async def join_specific_worker(
        ctx: commands.Context,
        worker_index: int,
        voice_channel: discord.VoiceChannel | discord.StageChannel,
    ) -> tuple[commands.Bot | None, discord.VoiceClient | None]:
        if not ctx.guild:
            return None, None
        if worker_index < 0 or worker_index >= len(pool.bots):
            await ctx.send(f"رقم البوت غير موجود. المتاح من `1` إلى `{len(pool.bots)}`.")
            return None, None

        worker = pool.bots[worker_index]
        if not worker.is_ready():
            await ctx.send(f"**Music #{worker_index + 1:02d}** غير جاهز حالياً.")
            return None, None

        target_guild = worker.get_guild(ctx.guild.id)
        target_channel = target_guild.get_channel(voice_channel.id) if target_guild else None
        if not isinstance(target_channel, discord.VoiceChannel):
            await ctx.send(f"**Music #{worker_index + 1:02d}** غير موجود في هذا السيرفر أو الروم.")
            return None, None

        vc = next((c for c in worker.voice_clients if c.guild.id == ctx.guild.id), None)
        if vc and vc.is_connected():
            await vc.move_to(target_channel)
        else:
            vc = await target_channel.connect()

        return worker, vc

    async def leave_specific_worker(ctx: commands.Context, worker_index: int) -> None:
        if not ctx.guild:
            return
        if worker_index < 0 or worker_index >= len(pool.bots):
            await ctx.send(f"رقم البوت غير موجود. المتاح من `1` إلى `{len(pool.bots)}`.")
            return

        worker = pool.bots[worker_index]
        vc = next((c for c in worker.voice_clients if c.guild.id == ctx.guild.id), None)
        if vc and vc.is_connected():
            if vc.is_playing() or vc.is_paused():
                vc.stop()
            await vc.disconnect(force=True)
            pool.release_sessions_for_bot(worker_index)
            await ctx.send(f"تم إخراج **Music #{worker_index + 1:02d}** من الروم.")
        else:
            pool.release_sessions_for_bot(worker_index)
            await ctx.send(f"**Music #{worker_index + 1:02d}** ليس متصلاً بأي روم في هذا السيرفر.")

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

                worker, vc = await join_specific_worker(ctx, chosen_idx, voice_channel)
                if not worker or not vc:
                    return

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
                if vc.is_playing() or vc.is_paused():
                    vc.stop()
                await vc.disconnect(force=True)
            pool.release_channel(voice_channel.id)
            await ctx.send(f"تم إيقاف وفصل **Music #{session.bot_index + 1:02d}** من **{voice_channel.name}**.")

    @bot.command(name="دخول")
    async def cmd_join(ctx: commands.Context, bot_num: int | None = None) -> None:
        if not ctx.guild or not isinstance(ctx.author, discord.Member):
            return
        if not ctx.author.voice or not ctx.author.voice.channel:
            await ctx.send("ادخل روم صوتي أولاً ثم اكتب `!دخول 1`.")
            return
        if bot_num is None:
            await ctx.send(f"اكتب رقم البوت، مثلاً: `!دخول 1` (المتاح 1 إلى {len(pool.bots)}).")
            return

        voice_channel = ctx.author.voice.channel
        async with pool.lock:
            worker, _ = await join_specific_worker(ctx, bot_num - 1, voice_channel)
            if worker:
                await ctx.send(f"دخل **Music #{bot_num:02d}** إلى **{voice_channel.name}** بدون تشغيل.")

    @bot.command(name="خروج")
    async def cmd_leave(ctx: commands.Context, bot_num: int | None = None) -> None:
        if not ctx.guild:
            return
        if bot_num is None:
            await ctx.send(f"اكتب رقم البوت، مثلاً: `!خروج 1` أو `!خروج1`.")
            return
        async with pool.lock:
            await leave_specific_worker(ctx, bot_num - 1)

    @bot.command(name="جمع")
    async def cmd_gather(ctx: commands.Context) -> None:
        if not ctx.guild or not isinstance(ctx.author, discord.Member):
            return
        if not ctx.author.voice or not ctx.author.voice.channel:
            await ctx.send("ادخل الروم الصوتي أولاً ثم اكتب `!جمع`.")
            return

        target_channel_id = ctx.author.voice.channel.id
        joined = 0
        failed = 0

        async with pool.lock:
            for worker in pool.bots:
                if not worker.is_ready():
                    failed += 1
                    continue

                guild = worker.get_guild(ctx.guild.id)
                channel = guild.get_channel(target_channel_id) if guild else None
                if not isinstance(channel, discord.VoiceChannel):
                    failed += 1
                    continue

                try:
                    vc = next((c for c in worker.voice_clients if c.guild.id == ctx.guild.id), None)
                    if vc and vc.is_connected():
                        await vc.move_to(channel)
                    else:
                        await channel.connect()
                    joined += 1
                    await asyncio.sleep(0.8)
                except Exception:
                    failed += 1

        await ctx.send(f"دخل **{joined}** بوت إلى الروم (تعذر دخول **{failed}**).")

    @bot.command(name="فرق")
    async def cmd_scatter(ctx: commands.Context) -> None:
        if not ctx.guild:
            return

        left = 0
        async with pool.lock:
            for worker in pool.bots:
                vc = next((c for c in worker.voice_clients if c.guild.id == ctx.guild.id), None)
                if vc and vc.is_connected():
                    if vc.is_playing() or vc.is_paused():
                        vc.stop()
                    await vc.disconnect(force=True)
                    left += 1
            pool.sessions.clear()

        await ctx.send(f"تم فصل **{left}** بوت من السيرفر.")

    for i in range(1, MAX_INDEXED_BOTS + 1):
        def make_play_cmd(idx_zero: int):
            @bot.command(name=f"ش{idx_zero + 1}")
            async def _play_indexed(ctx: commands.Context, *, query: str | None = None) -> None:
                if not ctx.guild or not isinstance(ctx.author, discord.Member):
                    return
                if not ctx.author.voice or not ctx.author.voice.channel:
                    await ctx.send("ادخل روم صوتي أولاً.")
                    return
                if not query:
                    await ctx.send(f"اكتب اسم الأغنية أو الرابط بعد `!ش{idx_zero + 1}`.")
                    return

                voice_channel = ctx.author.voice.channel
                async with pool.lock:
                    worker, vc = await join_specific_worker(ctx, idx_zero, voice_channel)
                    if not worker or not vc:
                        return

                    session = pool.sessions.get(voice_channel.id)
                    if session is None or session.bot_index != idx_zero:
                        session = RoomSession(bot_index=idx_zero)
                        pool.sessions[voice_channel.id] = session

                    session.queue.append(query)
                    if not vc.is_playing() and not vc.is_paused():
                        await play_next(worker, idx_zero, voice_channel.id, ctx.channel)
                    else:
                        await ctx.send(f"تمت إضافة المقطع إلى قائمة **Music #{idx_zero + 1:02d}**.")
            return _play_indexed

        def make_join_cmd(idx_zero: int):
            @bot.command(name=f"دخول{idx_zero + 1}")
            async def _join_indexed(ctx: commands.Context) -> None:
                if not ctx.guild or not isinstance(ctx.author, discord.Member):
                    return
                if not ctx.author.voice or not ctx.author.voice.channel:
                    await ctx.send("ادخل روم صوتي أولاً.")
                    return

                voice_channel = ctx.author.voice.channel
                async with pool.lock:
                    worker, _ = await join_specific_worker(ctx, idx_zero, voice_channel)
                    if worker:
                        await ctx.send(f"دخل **Music #{idx_zero + 1:02d}** إلى **{voice_channel.name}**.")
            return _join_indexed

        def make_leave_cmd(idx_zero: int):
            @bot.command(name=f"خروج{idx_zero + 1}")
            async def _leave_indexed(ctx: commands.Context) -> None:
                async with pool.lock:
                    await leave_specific_worker(ctx, idx_zero)
            return _leave_indexed

        make_play_cmd(i - 1)
        make_join_cmd(i - 1)
        make_leave_cmd(i - 1)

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
