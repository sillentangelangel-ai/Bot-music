import asyncio
import json
import os
import re
import shutil
import uuid
from collections import deque
from dataclasses import dataclass, field
from urllib.parse import quote
from aiohttp import web
import discord
from discord.ext import commands

PREFIX = "!"
YT_DLP_TIMEOUT = 35
DEFAULT_VOLUME = 100


@dataclass
class Track:
    title: str
    query_or_url: str
    duration: str = "00:00"
    local_path: str | None = None


@dataclass
class PlayerState:
    bot_index: int
    queue: deque[Track] = field(default_factory=deque)
    current: Track | None = None
    volume: int = DEFAULT_VOLUME
    loop: bool = False
    text_channel_id: int | None = None
    panel_message: discord.Message | None = None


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


def format_duration(seconds: float | int | None) -> str:
    if not seconds:
        return "00:00"
    total = int(seconds)
    mins, secs = divmod(total, 60)
    hours, mins = divmod(mins, 60)
    if hours:
        return f"{hours:02d}:{mins:02d}:{secs:02d}"
    return f"{mins:02d}:{secs:02d}"


def pick_bot_index(
    bots: list[commands.Bot],
    states: dict[int, PlayerState],
    ctx: commands.Context,
    raw: str | None,
) -> tuple[int, str]:
    text = (raw or "").strip()

    if ctx.message.mentions:
        target_id = ctx.message.mentions[0].id
        rest = re.sub(r"<@!?\d+>", "", text, count=1).strip()
        for idx, b in enumerate(bots):
            if b.user and b.user.id == target_id:
                return idx, rest
        return 0, rest

    m = re.match(r"^(\d+)(?:\s+(.*))?$", text)
    if m:
        idx = int(m.group(1)) - 1
        rest = (m.group(2) or "").strip()
        if 0 <= idx < len(bots):
            return idx, rest

    vc_id = (
        ctx.author.voice.channel.id
        if ctx.author and ctx.author.voice and ctx.author.voice.channel
        else None
    )
    if vc_id and vc_id in states:
        return states[vc_id].bot_index, text

    return 0, text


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


async def download_track_to_tmp(target: str, extra_args: list[str] | None = None) -> Track | None:
    file_id = uuid.uuid4().hex
    out_template = f"/tmp/music_{file_id}.%(ext)s"
    cmd = [
        "yt-dlp",
        "-f",
        "bestaudio[ext=m4a]/bestaudio/best",
        "--no-playlist",
        "--no-warnings",
        "--print-json",
        "-o",
        out_template,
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

    lines = [x.strip() for x in out.decode("utf-8", errors="ignore").splitlines() if x.strip()]
    if not lines:
        err_text = err.decode("utf-8", errors="ignore").strip()
        if err_text:
            print(f"YT-DLP ERR ({target}): {err_text[-300:]}")
        return None

    try:
        data = json.loads(lines[-1])
        title = str(data.get("title") or target).strip()
        duration = format_duration(data.get("duration"))
        downloaded_file = None
        for fname in os.listdir("/tmp"):
            if fname.startswith(f"music_{file_id}."):
                downloaded_file = os.path.join("/tmp", fname)
                break
        if not downloaded_file or not os.path.exists(downloaded_file) or os.path.getsize(downloaded_file) == 0:
            return None
        print(f"DOWNLOADED: {downloaded_file} ({os.path.getsize(downloaded_file)} bytes)")
        return Track(title=title, query_or_url=target, duration=duration, local_path=downloaded_file)
    except Exception as e:
        print(f"PARSE ERR: {e}")
        return None


async def resolve_and_download(query: str) -> Track:
    cleaned = query.strip()

    if "open.spotify.com" in cleaned:
        spotify_title = await fetch_spotify_title(cleaned)
        cleaned = (
            spotify_title
            or cleaned.split("?")[0].rstrip("/").split("/")[-1].replace("-", " ")
        )

    if re.match(r"^https?://", cleaned):
        track = await download_track_to_tmp(cleaned)
        if track:
            return track
        raise RuntimeError("Unable to download audio from URL.")

    yt_track = await download_track_to_tmp(
        f"ytsearch1:{cleaned}",
        extra_args=["--extractor-args", "youtube:player_client=android,web"],
    )
    if yt_track:
        return yt_track

    sc_track = await download_track_to_tmp(f"scsearch1:{cleaned}")
    if sc_track:
        return sc_track

    raise RuntimeError("Unable to resolve track from YouTube or SoundCloud.")


def cleanup_file(path: str | None) -> None:
    if path and os.path.exists(path):
        try:
            os.remove(path)
        except Exception:
            pass


def build_now_playing_embed(state: PlayerState, bot_name: str) -> discord.Embed:
    track = state.current
    title = track.title if track else "No Track"
    duration = track.duration if track else "00:00"
    loop_label = "Enabled" if state.loop else "Disabled"

    embed = discord.Embed(
        title="Now Playing",
        description=f"**{title}**",
        color=0x2B2D31,
    )
    embed.add_field(
        name="Status",
        value=f"Volume: `{state.volume}`  •  Loop: `{loop_label}`  •  `{duration}`",
        inline=False,
    )
    embed.set_footer(text=bot_name)
    return embed


def build_no_queue_embed() -> discord.Embed:
    return discord.Embed(
        title="No Queue",
        description="Queue is currently empty. Add some tracks first",
        color=0x2B2D31,
    )


def build_volume_embed(volume: int, valid: bool = True) -> discord.Embed:
    desc = (
        f"Current Volume: `{volume}`"
        if valid
        else f"Please provide a valid volume between 0 and 150.\nCurrent Volume: `{volume}`"
    )
    return discord.Embed(title="Volume", description=desc, color=0x2B2D31)


class MusicControlsView(discord.ui.View):
    def __init__(self, router_controls: "RouterControls", channel_id: int) -> None:
        super().__init__(timeout=None)
        self.router_controls = router_controls
        self.channel_id = channel_id

    @discord.ui.button(label="Pause / Resume", style=discord.ButtonStyle.secondary)
    async def toggle_pause(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self.router_controls.handle_toggle_pause(interaction, self.channel_id)

    @discord.ui.button(label="Skip", style=discord.ButtonStyle.secondary)
    async def skip_track(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self.router_controls.handle_skip(interaction, self.channel_id)

    @discord.ui.button(label="Stop", style=discord.ButtonStyle.danger)
    async def stop_player(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self.router_controls.handle_stop(interaction, self.channel_id)

    @discord.ui.button(label="Open Music Controls", style=discord.ButtonStyle.secondary, row=1)
    async def open_controls(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self.router_controls.handle_open_controls(interaction, self.channel_id)


class RouterControls:
    def __init__(
        self,
        bots: list[commands.Bot],
        states: dict[int, PlayerState],
        ffmpeg_exe: str,
    ) -> None:
        self.bots = bots
        self.states = states
        self.ffmpeg_exe = ffmpeg_exe

    def get_vc(self, bot_index: int, guild_id: int) -> discord.VoiceClient | None:
        bot = self.bots[bot_index]
        return next((c for c in bot.voice_clients if c.guild.id == guild_id), None)

    async def start_track(self, channel_id: int, guild_id: int) -> None:
        state = self.states.get(channel_id)
        if not state:
            return
        bot = self.bots[state.bot_index]
        vc = self.get_vc(state.bot_index, guild_id)
        if not vc or not vc.is_connected():
            return

        if not state.queue:
            state.current = None
            text_ch = bot.get_channel(channel_id)
            if isinstance(text_ch, discord.abc.Messageable):
                await text_ch.send(embed=build_no_queue_embed(), delete_after=15)
            return

        track = state.queue.popleft()
        if not track.local_path or not os.path.exists(track.local_path):
            try:
                track = await resolve_and_download(track.query_or_url)
            except Exception as e:
                print(f"RE-DOWNLOAD ERR: {e}")
                await self.start_track(channel_id, guild_id)
                return

        state.current = track

        def after_play(err: Exception | None) -> None:
            print(f"AFTER PLAY ({bot.user}): {err!r}")
            finished = state.current
            if state.loop and finished:
                state.queue.appendleft(finished)
            elif finished:
                cleanup_file(finished.local_path)
            fut = asyncio.run_coroutine_threadsafe(
                self.start_track(channel_id, guild_id),
                bot.loop,
            )
            try:
                fut.result(timeout=5)
            except Exception:
                pass

        pcm = discord.FFmpegPCMAudio(
            track.local_path,
            executable=self.ffmpeg_exe,
            options="-vn",
        )
        gain = min(max((state.volume / 100.0) * 1.25, 0.0), 2.0)
        source = discord.PCMVolumeTransformer(pcm, volume=gain)
        vc.play(source, after=after_play)

        text_ch = bot.get_channel(channel_id)
        if isinstance(text_ch, discord.abc.Messageable):
            view = MusicControlsView(self, channel_id)
            embed = build_now_playing_embed(state, bot.user.display_name if bot.user else "Music")
            state.panel_message = await text_ch.send(embed=embed, view=view)

    async def handle_toggle_pause(self, interaction: discord.Interaction, channel_id: int) -> None:
        if not interaction.guild:
            return
        state = self.states.get(channel_id)
        if not state:
            await interaction.response.send_message(embed=build_no_queue_embed(), ephemeral=True)
            return
        vc = self.get_vc(state.bot_index, interaction.guild.id)
        if not vc:
            await interaction.response.send_message(embed=build_no_queue_embed(), ephemeral=True)
            return
        if vc.is_playing():
            vc.pause()
            await interaction.response.send_message("Paused", ephemeral=True)
        elif vc.is_paused():
            vc.resume()
            await interaction.response.send_message("Resumed", ephemeral=True)
        else:
            await interaction.response.send_message(embed=build_no_queue_embed(), ephemeral=True)

    async def handle_skip(self, interaction: discord.Interaction, channel_id: int) -> None:
        if not interaction.guild:
            return
        state = self.states.get(channel_id)
        if not state:
            await interaction.response.send_message(embed=build_no_queue_embed(), ephemeral=True)
            return
        vc = self.get_vc(state.bot_index, interaction.guild.id)
        if vc and (vc.is_playing() or vc.is_paused()):
            state.loop = False
            vc.stop()
            await interaction.response.send_message("Skipped", ephemeral=True)
        else:
            await interaction.response.send_message(embed=build_no_queue_embed(), ephemeral=True)

    async def handle_stop(self, interaction: discord.Interaction, channel_id: int) -> None:
        if not interaction.guild:
            return
        state = self.states.get(channel_id)
        if not state:
            await interaction.response.send_message(embed=build_no_queue_embed(), ephemeral=True)
            return
        for t in state.queue:
            cleanup_file(t.local_path)
        state.queue.clear()
        if state.current:
            cleanup_file(state.current.local_path)
        state.current = None
        vc = self.get_vc(state.bot_index, interaction.guild.id)
        if vc and (vc.is_playing() or vc.is_paused()):
            vc.stop()
        await interaction.response.send_message("Stopped", ephemeral=True)

    async def handle_open_controls(self, interaction: discord.Interaction, channel_id: int) -> None:
        state = self.states.get(channel_id)
        if not state or not state.current:
            await interaction.response.send_message(embed=build_no_queue_embed(), ephemeral=True)
            return
        bot = self.bots[state.bot_index]
        embed = build_now_playing_embed(state, bot.user.display_name if bot.user else "Music")
        await interaction.response.send_message(embed=embed, ephemeral=True)


def create_router(
    bots: list[commands.Bot],
    states: dict[int, PlayerState],
    ffmpeg_exe: str,
) -> commands.Bot:
    intents = discord.Intents.default()
    intents.message_content = True
    intents.voice_states = True

    router = commands.Bot(command_prefix=PREFIX, intents=intents)
    controls = RouterControls(bots, states, ffmpeg_exe)

    async def require_voice_chat(ctx: commands.Context) -> discord.VoiceChannel | None:
        if not ctx.guild or not isinstance(ctx.author, discord.Member):
            return None
        vc_state = ctx.author.voice
        if not vc_state or not isinstance(vc_state.channel, discord.VoiceChannel):
            await ctx.send("Join a voice channel first.")
            return None
        if ctx.channel.id != vc_state.channel.id:
            await ctx.send(f"Use commands inside **{vc_state.channel.name}** chat only.")
            return None
        return vc_state.channel

    async def connect_bot(bot_index: int, guild_id: int, vc_id: int) -> discord.VoiceClient | None:
        bot = bots[bot_index]
        guild = bot.get_guild(guild_id)
        ch = guild.get_channel(vc_id) if guild else None
        if not isinstance(ch, discord.VoiceChannel):
            return None
        vc = next((c for c in bot.voice_clients if c.guild.id == guild_id), None)
        if vc and vc.is_connected():
            if vc.channel.id != vc_id:
                await vc.move_to(ch)
            return vc
        return await ch.connect(timeout=15.0, reconnect=True)

    @router.event
    async def on_ready() -> None:
        print(f"Router ready: {router.user} ({router.user.id}) | ffmpeg={ffmpeg_exe}")

    @router.command(name="دخول")
    async def cmd_join(ctx: commands.Context, *, raw: str | None = None) -> None:
        vc_ch = await require_voice_chat(ctx)
        if not vc_ch:
            return
        idx, _ = pick_bot_index(bots, states, ctx, raw)
        vc = await connect_bot(idx, ctx.guild.id, vc_ch.id)
        if not vc:
            await ctx.send("Failed to join voice channel.")
            return
        state = states.setdefault(vc_ch.id, PlayerState(bot_index=idx, text_channel_id=vc_ch.id))
        state.bot_index = idx
        await ctx.send(f"Joined **{bots[idx].user.display_name}**.")

    @router.command(name="ش")
    async def cmd_play(ctx: commands.Context, *, raw: str | None = None) -> None:
        vc_ch = await require_voice_chat(ctx)
        if not vc_ch:
            return
        idx, query = pick_bot_index(bots, states, ctx, raw)
        if not query:
            await ctx.send("Provide a song name or link after `!ش`.")
            return
        vc = await connect_bot(idx, ctx.guild.id, vc_ch.id)
        if not vc:
            await ctx.send("Failed to join voice channel.")
            return

        try:
            track = await resolve_and_download(query)
        except Exception as e:
            await ctx.send(f"Error: {e}")
            return

        state = states.setdefault(vc_ch.id, PlayerState(bot_index=idx, text_channel_id=vc_ch.id))
        state.bot_index = idx
        state.queue.append(track)

        if not vc.is_playing() and not vc.is_paused():
            await controls.start_track(vc_ch.id, ctx.guild.id)
        else:
            await ctx.send(f"Added **{track.title}** to queue.")

    @router.command(name="توقيف")
    async def cmd_stop(ctx: commands.Context, *, raw: str | None = None) -> None:
        vc_ch = await require_voice_chat(ctx)
        if not vc_ch:
            return
        idx, _ = pick_bot_index(bots, states, ctx, raw)
        state = states.get(vc_ch.id)
        if state:
            for t in state.queue:
                cleanup_file(t.local_path)
            state.queue.clear()
            if state.current:
                cleanup_file(state.current.local_path)
            state.current = None
        vc = next((c for c in bots[idx].voice_clients if c.guild.id == ctx.guild.id), None)
        if vc and (vc.is_playing() or vc.is_paused()):
            vc.stop()
            await ctx.send("Stopped.")
        else:
            await ctx.send(embed=build_no_queue_embed())

    @router.command(name="خروج")
    async def cmd_leave(ctx: commands.Context, *, raw: str | None = None) -> None:
        vc_ch = await require_voice_chat(ctx)
        if not vc_ch:
            return
        idx, _ = pick_bot_index(bots, states, ctx, raw)
        vc = next((c for c in bots[idx].voice_clients if c.guild.id == ctx.guild.id), None)
        if vc and vc.is_connected():
            if vc.is_playing() or vc.is_paused():
                vc.stop()
            await vc.disconnect(force=True)
            old = states.pop(vc_ch.id, None)
            if old:
                for t in old.queue:
                    cleanup_file(t.local_path)
                if old.current:
                    cleanup_file(old.current.local_path)
            await ctx.send(f"Disconnected **{bots[idx].user.display_name}**.")
        else:
            await ctx.send(embed=build_no_queue_embed())

    @router.command(name="صوت")
    async def cmd_volume(ctx: commands.Context, value: int | None = None) -> None:
        vc_ch = await require_voice_chat(ctx)
        if not vc_ch:
            return
        state = states.setdefault(vc_ch.id, PlayerState(bot_index=0, text_channel_id=vc_ch.id))
        if value is None or not (0 <= value <= 150):
            await ctx.send(embed=build_volume_embed(state.volume, valid=False))
            return
        state.volume = value
        vc = next((c for c in bots[state.bot_index].voice_clients if c.guild.id == ctx.guild.id), None)
        if vc and isinstance(vc.source, discord.PCMVolumeTransformer):
            vc.source.volume = min(max((value / 100.0) * 1.25, 0.0), 2.0)
        await ctx.send(embed=build_volume_embed(state.volume, valid=True))

    @router.command(name="تكرار")
    async def cmd_loop(ctx: commands.Context) -> None:
        vc_ch = await require_voice_chat(ctx)
        if not vc_ch:
            return
        state = states.setdefault(vc_ch.id, PlayerState(bot_index=0, text_channel_id=vc_ch.id))
        state.loop = not state.loop
        await ctx.send(f"Loop: `{'Enabled' if state.loop else 'Disabled'}`")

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
        raise RuntimeError("MUSIC_TOKENS is empty")

    asyncio.create_task(start_health())

    ffmpeg_exe = get_ffmpeg_executable()
    states: dict[int, PlayerState] = {}
    bots: list[commands.Bot] = []
    tasks: list[asyncio.Task] = []

    bots.append(create_router(bots, states, ffmpeg_exe))
    for i in range(1, len(tokens)):
        bots.append(create_worker(i))

    for i, token in enumerate(tokens):
        tasks.append(asyncio.create_task(bots[i].start(token)))
        await asyncio.sleep(2.0)

    await asyncio.gather(*tasks)


if __name__ == "__main__":
    asyncio.run(main())
