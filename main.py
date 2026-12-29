import asyncio
from dataclasses import dataclass, field
import os
import re
from urllib.parse import urlparse
from aiohttp import web
import discord
from discord.ext import commands

PREFIX = "!"
PORT = int(os.getenv("PORT", "10000"))
FFMPEG_PATH = os.getenv("FFMPEG_PATH", "ffmpeg")


@dataclass
class VoiceSession:
    queue: list[dict[str, str]] = field(default_factory=list)
    text_channel_id: int | None = None
    voice_channel_id: int | None = None
    current_track: dict[str, str] | None = None
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


def parse_tokens() -> list[str]:
    raw = os.getenv("MUSIC_TOKENS") or os.getenv("DISCORD_TOKEN") or ""
    tokens: list[str] = []
    seen: set[str] = set()
    for part in raw.replace("\n", ",").split(","):
        token = part.strip()
        if token and token not in seen:
            seen.add(token)
            tokens.append(token)
    return tokens


def is_valid_url(value: str) -> bool:
    try:
        parsed = urlparse(value.strip())
        return parsed.scheme in ("http", "https") and bool(parsed.netloc)
    except Exception:
        return False


def extract_mention_command(content: str, bot_id: int) -> tuple[str, str] | None:
    """
    يدعم الصيغتين:
      - !دخول @Bot
      - !ش @Bot <url>
      - !@Bot دخول
      - !@Bot ش <url>
    """
    text = content.strip()
    mention = rf"<@!?{bot_id}>"

    m = re.match(rf"^!\s*(\S+)\s+{mention}(?:\s+(.*))?$", text, flags=re.IGNORECASE | re.DOTALL)
    if m:
        return m.group(1).lower(), (m.group(2) or "").strip()

    m = re.match(rf"^!\s*{mention}\s+(\S+)(?:\s+(.*))?$", text, flags=re.IGNORECASE | re.DOTALL)
    if m:
        return m.group(1).lower(), (m.group(2) or "").strip()

    return None


def build_ffmpeg_source(url: str) -> discord.FFmpegPCMAudio:
    before_opts = (
        "-reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5 "
        "-analyzeduration 0 -loglevel error"
    )
    return discord.FFmpegPCMAudio(
        url,
        executable=FFMPEG_PATH,
        before_options=before_opts,
        options="-vn -f s16le -ar 48000 -ac 2",
    )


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
    sessions: dict[tuple[int, int], VoiceSession] = {}

    def get_session(guild_id: int, bot_id: int) -> VoiceSession:
        key = (guild_id, bot_id)
        if key not in sessions:
            sessions[key] = VoiceSession()
        return sessions[key]

    def get_bot_voice_channel_id(guild: discord.Guild, session: VoiceSession) -> int | None:
        vc = guild.voice_client
        if vc and vc.channel:
            return vc.channel.id
        return session.voice_channel_id

    async def ensure_voice_connection(
        message: discord.Message,
        session: VoiceSession,
    ) -> discord.VoiceClient | None:
        member = message.author if isinstance(message.author, discord.Member) else None
        voice_channel = member.voice.channel if (member and member.voice) else None
        if not voice_channel:
            await message.reply("ادخل روم صوتي أولاً.")
            return None

        guild = message.guild
        assert guild is not None

        async with session.lock:
            vc = guild.voice_client
            try:
                if vc and vc.is_connected():
                    if vc.channel != voice_channel:
                        await vc.move_to(voice_channel)
                else:
                    if vc:
                        await vc.disconnect(force=True)
                    vc = await voice_channel.connect(self_deaf=True, timeout=20.0, reconnect=True)
            except Exception as exc:
                print(f"[Bot {index + 1}] Voice connect error: {exc}")
                await message.reply("تعذر تثبيت الاتصال بالروم الصوتي.")
                return None

            session.voice_channel_id = voice_channel.id
            return vc

    async def play_next(guild: discord.Guild, bot_id: int, session: VoiceSession) -> None:
        async with session.lock:
            vc = guild.voice_client
            if not vc or not vc.is_connected():
                session.current_track = None
                return

            if not session.queue:
                session.current_track = None
                return

            if vc.is_playing() or vc.is_paused():
                return

            track = session.queue.pop(0)
            session.current_track = track

            def after_play(error: Exception | None) -> None:
                if error:
                    print(f"[Bot {index + 1}] Playback error: {error}")
                fut = asyncio.run_coroutine_threadsafe(
                    play_next(guild, bot_id, session),
                    bot.loop,
                )
                try:
                    fut.result(timeout=5)
                except Exception:
                    pass

            source = build_ffmpeg_source(track["url"])
            vc.play(source, after=after_play)

            if session.text_channel_id:
                ch = guild.get_channel(session.text_channel_id)
                if isinstance(ch, discord.TextChannel):
                    asyncio.create_task(ch.send(f"جاري التشغيل: {track['label']}"))

    @bot.event
    async def on_ready():
        print(f"[Bot {index + 1}] Logged in as {bot.user}")

    @bot.event
    async def on_voice_state_update(
        member: discord.Member,
        before: discord.VoiceState,
        after: discord.VoiceState,
    ):
        if not bot.user or member.id != bot.user.id:
            return
        session = get_session(member.guild.id, bot.user.id)
        if after.channel:
            session.voice_channel_id = after.channel.id
        elif before.channel and not after.channel:
            session.voice_channel_id = None
            session.current_track = None
            session.queue.clear()

    @bot.event
    async def on_message(message: discord.Message):
        if message.author.bot or not message.guild or not bot.user:
            return
        if not message.content.startswith(PREFIX):
            return

        guild = message.guild
        bot_id = bot.user.id
        session = get_session(guild.id, bot_id)

        member = message.author if isinstance(message.author, discord.Member) else None
        user_voice_id = member.voice.channel.id if (member and member.voice and member.voice.channel) else None
        bot_voice_id = get_bot_voice_channel_id(guild, session)

        parsed = extract_mention_command(message.content, bot_id)
        mentioned = parsed is not None

        if mentioned:
            command, rest = parsed
        else:
            parts = message.content[len(PREFIX):].strip().split()
            if not parts:
                return
            command = parts[0].lower()
            rest = " ".join(parts[1:]).strip()

            # بدون منشن: يُسمح فقط بأوامر التحكم للبوت الموجود في نفس رومك الصوتي
            if command not in ("توقيف", "stop", "تخطي", "skip"):
                return
            if not user_voice_id or not bot_voice_id or user_voice_id != bot_voice_id:
                return

        session.text_channel_id = message.channel.id

        if command in ("دخول", "join"):
            if not mentioned:
                return
            vc = await ensure_voice_connection(message, session)
            if vc and vc.channel:
                await message.reply(f"دخلت الروم: **{vc.channel.name}**")
            return

        if command in ("ش", "play"):
            if not mentioned:
                return
            target = rest.split()[0] if rest else ""
            if not is_valid_url(target):
                await message.reply(
                    "اكتب رابط صوتي أو بث مباشر بعد المنشن (مثال: `!ش @Bot https://example.com/audio.mp3`)."
                )
                return

            vc = await ensure_voice_connection(message, session)
            if not vc:
                return

            session.queue.append({"url": target, "label": target})
            if not vc.is_playing() and not vc.is_paused():
                await message.reply("تمت الإضافة وبدأ التشغيل.")
                await play_next(guild, bot_id, session)
            else:
                await message.reply(f"تمت الإضافة للقائمة (الدور: {len(session.queue)}).")
            return

        if command in ("تخطي", "skip"):
            vc = guild.voice_client
            if not vc or (not vc.is_playing() and not vc.is_paused()):
                await message.reply("ما فيه مقطع شغال حالياً.")
                return
            vc.stop()
            await message.reply("تم التخطي.")
            return

        if command in ("توقيف", "stop"):
            async with session.lock:
                session.queue.clear()
                session.current_track = None
                session.voice_channel_id = None
                vc = guild.voice_client
                if vc:
                    if vc.is_playing() or vc.is_paused():
                        vc.stop()
                    await vc.disconnect(force=True)
            await message.reply("تم الإيقاف والخروج من الروم.")
            return

    return bot


async def run_all() -> None:
    tokens = parse_tokens()
    if not tokens:
        raise RuntimeError("MUSIC_TOKENS (or DISCORD_TOKEN) is missing")

    await start_health_server()

    tasks = [
        asyncio.create_task(build_bot(idx).start(token))
        for idx, token in enumerate(tokens)
    ]
    await asyncio.gather(*tasks)


if __name__ == "__main__":
    asyncio.run(run_all())
