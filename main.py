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
MENTION_RE = re.compile(r"^<@!?(\d+)>(?:\s+(.*))?$")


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


def parse_mention_and_rest(raw: str | None) -> tuple[int | None, str]:
    if not raw:
        return None, ""
    match = MENTION_RE.match(raw.strip())
    if not match:
        return None, raw.strip()
    return int(match.group(1)), (match.group(2) or "").strip()


def get_mentioned_user_id(ctx: commands.Context, raw: str | None) -> tuple[int | None, str]:
    if ctx.message.mentions:
        target_id = ctx.message.mentions[0].id
        rest = re.sub(r"<@!?\d+>", "", raw or "", count=1).strip()
        return target_id, rest
    return parse_mention_and_rest(raw)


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

    def find_index_by_user_id(self, user_id: int) -> int | None:
        for idx, bot in enumerate(self.bots):
            if bot.user and bot.user.id == user_id:
                return idx
        return None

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
        print(f"[Music #{bot_index + 1:02d} | {role}] متصل كـ {bot.user} (ID: {bot.user.id})")

    if not is_router:
        return bot

    async def require_voice_chat(ctx: commands.Context) -> discord.VoiceChannel | None:
        if not ctx.guild or not isinstance(ctx.author, discord.Member):
            return None
        voice_state = ctx.author.voice
        if not voice_state or not isinstance(voice_state.channel, discord.VoiceChannel):
            await ctx.send("ادخل روم صوتي أولاً.")
            return None
        voice_channel = voice_state.channel
        if ctx.channel.id != voice_channel.id:
            await ctx.send(f"اكتب الأمر داخل شات الروم الصوتي **{voice_channel.name}** فقط.")
            return None
        return voice_channel

    async def join_worker_in_channel(
        ctx: commands.Context,
        worker_index: int,
        voice_channel: discord.VoiceChannel,
    ) -> tuple[commands.Bot | None, discord.VoiceClient | None]:
        if not ctx.guild:
            return None, None
        if worker_index < 0 or worker_index >= len(pool.bots):
            await ctx.send("البوت الممنشن غير ضمن قائمة `MUSIC_TOKENS`.")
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

    async def stop_worker_in_channel(
        ctx: commands.Context,
        worker_index: int,
        voice_channel: discord.VoiceChannel,
        disconnect: bool,
    ) -> None:
        if worker_index < 0 or worker_index >= len(pool.bots):
            await ctx.send("البوت الممنشن غير ضمن قائمة `MUSIC_TOKENS`.")
            return

        worker = pool.bots[worker_index]
        vc = next(
            (c for c in worker.voice_clients if c.channel and c.channel.id == voice_channel.id),
            None,
        )
        session = pool.sessions.get(voice_channel.id)
        if session and session.bot_index == worker_index:
            session.queue.clear()
            session.current = None

        if vc and vc.is_connected():
            if vc.is_playing() or vc.is_paused():
                vc.stop()
            if disconnect:
                await vc.disconnect(force=True)
                pool.release_sessions_for_bot(worker_index)
                await ctx.send(f"تم إيقاف وإخراج **Music #{worker_index + 1:02d}** من **{voice_channel.name}**.")
            else:
                await ctx.send(f"تم إيقاف التشغيل في **Music #{worker_index + 1:02d}**.")
        else:
            if disconnect:
                pool.release_sessions_for_bot(worker_index)
            await ctx.send(f"**Music #{worker_index + 1:02d}** ليس متصلاً في هذا الروم.")

    @bot.command(name="دخول")
    async def cmd_join(ctx: commands.Context, *, args: str | None = None) -> None:
        voice_channel = await require_voice_chat(ctx)
        if not voice_channel:
            return

        target_id, _ = get_mentioned_user_id(ctx, args)
        if target_id is None:
            await ctx.send("منشن البوت بعد الأمر، مثال: `!دخول @Bot`")
            return

        worker_index = pool.find_index_by_user_id(target_id)
        if worker_index is None:
            await ctx.send("هذا المنشن ليس لأي بوت موجود في `MUSIC_TOKENS`.")
            return

        async with pool.lock:
            worker, _ = await join_worker_in_channel(ctx, worker_index, voice_channel)
            if worker:
                await ctx.send(f"دخل **Music #{worker_index + 1:02d}** إلى **{voice_channel.name}**.")

    @bot.command(name="خروج")
    async def cmd_leave(ctx: commands.Context, *, args: str | None = None) -> None:
        voice_channel = await require_voice_chat(ctx)
        if not voice_channel:
            return

        target_id, _ = get_mentioned_user_id(ctx, args)
        if target_id is None:
            await ctx.send("منشن البوت بعد الأمر، مثال: `!خروج @Bot`")
            return

        worker_index = pool.find_index_by_user_id(target_id)
        if worker_index is None:
            await ctx.send("هذا المنشن ليس لأي بوت موجود في `MUSIC_TOKENS`.")
            return

        async with pool.lock:
            await stop_worker_in_channel(ctx, worker_index, voice_channel, disconnect=True)

    @bot.command(name="ش")
    async def cmd_play(ctx: commands.Context, *, raw: str | None = None) -> None:
        voice_channel = await require_voice_chat(ctx)
        if not voice_channel:
            return
        if not raw:
            await ctx.send("اكتب `!ش اسم الأغنية` أو `!ش @Bot اسم الأغنية`.")
            return

        target_id, query = get_mentioned_user_id(ctx, raw)
        if not query:
            await ctx.send("اكتب اسم الأغنية أو الرابط بعد المنشن.")
            return

        async with pool.lock:
            if target_id is not None:
                chosen_idx = pool.find_index_by_user_id(target_id)
                if chosen_idx is None:
                    await ctx.send("هذا المنشن ليس لأي بوت موجود في `MUSIC_TOKENS`.")
                    return
                worker, vc = await join_worker_in_channel(ctx, chosen_idx, voice_channel)
                if not worker or not vc:
                    return
                session = pool.sessions.get(voice_channel.id)
                if session is None or session.bot_index != chosen_idx:
                    session = RoomSession(bot_index=chosen_idx)
                    pool.sessions[voice_channel.id] = session
            else:
                session = pool.sessions.get(voice_channel.id)
                if session is None:
                    chosen_idx = pool.get_free_bot_index()
                    if chosen_idx is None:
                        await ctx.send("كل البوتات في `MUSIC_TOKENS` مشغولة حالياً.")
                        return
                    worker, vc = await join_worker_in_channel(ctx, chosen_idx, voice_channel)
                    if not worker or not vc:
                        return
                    session = RoomSession(bot_index=chosen_idx)
                    pool.sessions[voice_channel.id] = session
                    await ctx.send(f"دخل **Music #{chosen_idx + 1:02d}** إلى **{voice_channel.name}**.")
                else:
                    chosen_idx = session.bot_index
                    worker = pool.bots[chosen_idx]
                    vc = next(
                        (c for c in worker.voice_clients if c.channel and c.channel.id == voice_channel.id),
                        None,
                    )
                    if not vc or not vc.is_connected():
                        worker, vc = await join_worker_in_channel(ctx, chosen_idx, voice_channel)
                        if not worker or not vc:
                            return

            session.queue.append(query)
            if not vc.is_playing() and not vc.is_paused():
                await play_next(worker, chosen_idx, voice_channel.id, ctx.channel)
            else:
                await ctx.send(f"تمت إضافة المقطع إلى قائمة **Music #{chosen_idx + 1:02d}**.")

    @bot.command(name="توقيف")
    async def cmd_stop(ctx: commands.Context, *, args: str | None = None) -> None:
        voice_channel = await require_voice_chat(ctx)
        if not voice_channel:
            return

        target_id, _ = get_mentioned_user_id(ctx, args)
        async with pool.lock:
            if target_id is not None:
                worker_index = pool.find_index_by_user_id(target_id)
                if worker_index is None:
                    await ctx.send("هذا المنشن ليس لأي بوت موجود في `MUSIC_TOKENS`.")
                    return
                await stop_worker_in_channel(ctx, worker_index, voice_channel, disconnect=False)
                return

            session = pool.sessions.get(voice_channel.id)
            if not session:
                await ctx.send("لا يوجد بوت نشط في هذا الروم.")
                return
            await stop_worker_in_channel(ctx, session.bot_index, voice_channel, disconnect=False)

    @bot.command(name="جمع")
    async def cmd_gather(ctx: commands.Context) -> None:
        voice_channel = await require_voice_chat(ctx)
        if not voice_channel:
            return

        joined = 0
        failed = 0
        async with pool.lock:
            for idx in range(len(pool.bots)):
                worker, vc = await join_worker_in_channel(ctx, idx, voice_channel)
                if worker and vc:
                    joined += 1
                else:
                    failed += 1
                await asyncio.sleep(0.8)

        await ctx.send(f"دخل **{joined}** بوت إلى **{voice_channel.name}** (تعذر دخول **{failed}**).")

    @bot.command(name="فرق")
    async def cmd_scatter(ctx: commands.Context) -> None:
        voice_channel = await require_voice_chat(ctx)
        if not voice_channel:
            return

        left = 0
        async with pool.lock:
            for idx, worker in enumerate(pool.bots):
                vc = next(
                    (c for c in worker.voice_clients if c.channel and c.channel.id == voice_channel.id),
                    None,
                )
                if vc and vc.is_connected():
                    if vc.is_playing() or vc.is_paused():
                        vc.stop()
                    await vc.disconnect(force=True)
                    pool.release_sessions_for_bot(idx)
                    left += 1

        await ctx.send(f"تم إخراج **{left}** بوت من **{voice_channel.name}**.")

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
