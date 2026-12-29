import asyncio
import json
import os
from aiohttp import web
import discord


def load_bot_entries() -> list[dict]:
    """يقرأ التوكنات والرومات من متغيرات البيئة أو config.json."""
    raw_tokens = (
        os.getenv("MUSIC_TOKENS")
        or os.getenv("BOT_TOKENS")
        or ""
    ).strip()

    entries: list[dict] = []

    if os.path.exists("config.json"):
        with open("config.json", "r", encoding="utf-8") as f:
            data = json.load(f)
            if isinstance(data, list):
                entries.extend(data)
            elif isinstance(data, dict):
                entries.extend(data.get("bots", []))

    if raw_tokens:
        if raw_tokens.startswith("["):
            parsed = json.loads(raw_tokens)
            for item in parsed:
                if isinstance(item, str):
                    entries.append({"token": item.strip()})
                elif isinstance(item, dict):
                    entries.append(item)
        else:
            parts = [p.strip() for p in raw_tokens.replace("\n", ",").split(",") if p.strip()]
            for part in parts:
                pieces = part.split(":")
                entry = {"token": pieces[0]}
                if len(pieces) >= 2 and pieces[1].isdigit():
                    entry["guild_id"] = int(pieces[1])
                if len(pieces) >= 3 and pieces[2].isdigit():
                    entry["channel_id"] = int(pieces[2])
                entries.append(entry)

    default_guild = os.getenv("DEFAULT_GUILD_ID", "").strip()
    default_channel = os.getenv("DEFAULT_CHANNEL_ID", "").strip()

    cleaned: list[dict] = []
    for item in entries:
        token = (item.get("token") or "").strip()
        if not token:
            continue
        guild_id = item.get("guild_id") or (int(default_guild) if default_guild.isdigit() else None)
        channel_id = item.get("channel_id") or (int(default_channel) if default_channel.isdigit() else None)
        cleaned.append({
            "token": token,
            "guild_id": int(guild_id) if guild_id else None,
            "channel_id": int(channel_id) if channel_id else None,
            "self_deaf": bool(item.get("self_deaf", True)),
            "self_mute": bool(item.get("self_mute", False)),
        })
    return cleaned


async def connect_voice(
    client: discord.Client,
    guild_id: int | None,
    channel_id: int | None,
    self_deaf: bool,
    self_mute: bool,
) -> None:
    if not guild_id or not channel_id:
        print(f"[{client.user}] لم يتم تحديد guild_id أو channel_id؛ البوت متصل بدون فويس.")
        return

    while not client.is_closed():
        try:
            guild = client.get_guild(guild_id) or await client.fetch_guild(guild_id)
            channel = guild.get_channel(channel_id) or await guild.fetch_channel(channel_id)

            if not isinstance(channel, (discord.VoiceChannel, discord.StageChannel)):
                print(f"[{client.user}] الروم {channel_id} ليس رومة صوتية.")
                return

            vc = discord.utils.get(client.voice_clients, guild=guild)
            if vc is None or not vc.is_connected():
                vc = await channel.connect(reconnect=True, self_deaf=self_deaf, self_mute=self_mute)
                print(f"[{client.user}] دخل الفويس: {channel.name}")
            elif vc.channel.id != channel.id:
                await vc.move_to(channel)
                print(f"[{client.user}] انتقل إلى الفويس: {channel.name}")

        except Exception as exc:
            print(f"[{client.user}] خطأ في الاتصال بالفويس: {exc}")

        await asyncio.sleep(15)


def extract_mention_command(message: discord.Message, bot_user: discord.ClientUser | None) -> str | None:
    if not bot_user:
        return None
    content = message.content.strip()
    for prefix in (f"<@{bot_user.id}>", f"<@!{bot_user.id}>"):
        if content.startswith(prefix):
            return content[len(prefix):].strip()
    return None


async def run_single_bot(entry: dict, index: int) -> None:
    intents = discord.Intents.default()
    intents.guilds = True
    intents.voice_states = True
    intents.messages = True
    intents.message_content = True

    client = discord.Client(intents=intents)
    state = {
        "channel_id": entry["channel_id"],
        "manual_disconnect": False,
    }

    @client.event
    async def on_ready() -> None:
        print(f"[Bot #{index + 1}] جاهز: {client.user} ({client.user.id})")
        client.loop.create_task(
            connect_voice(
                client,
                entry["guild_id"],
                state["channel_id"],
                entry["self_deaf"],
                entry["self_mute"],
            )
        )

    @client.event
    async def on_voice_state_update(
        member: discord.Member,
        before: discord.VoiceState,
        after: discord.VoiceState,
    ) -> None:
        if not client.user or member.id != client.user.id:
            return
        if after.channel is None and not state["manual_disconnect"]:
            print(f"[{client.user}] خرج من الفويس؛ إعادة المحاولة...")
            await asyncio.sleep(3)
            await connect_voice(
                client,
                entry["guild_id"],
                state["channel_id"],
                entry["self_deaf"],
                entry["self_mute"],
            )

    @client.event
    async def on_message(message: discord.Message) -> None:
        if message.author.bot or not message.guild:
            return

        cmd = extract_mention_command(message, client.user)
        if not cmd:
            return

        parts = cmd.split()
        command = parts[0]

        if command == "!دخول":
            target_channel: discord.VoiceChannel | discord.StageChannel | None = None

            if len(parts) >= 2 and parts[1].isdigit():
                fetched = message.guild.get_channel(int(parts[1]))
                if isinstance(fetched, (discord.VoiceChannel, discord.StageChannel)):
                    target_channel = fetched
            elif isinstance(message.author, discord.Member) and message.author.voice and message.author.voice.channel:
                if isinstance(message.author.voice.channel, (discord.VoiceChannel, discord.StageChannel)):
                    target_channel = message.author.voice.channel

            if not target_channel:
                await message.reply("ادخل روم صوتي أولاً أو أرسل آيدي الفويس بعد الأمر.")
                return

            try:
                state["manual_disconnect"] = False
                state["channel_id"] = target_channel.id
                vc = discord.utils.get(client.voice_clients, guild=message.guild)
                if vc and vc.is_connected():
                    await vc.move_to(target_channel)
                else:
                    await target_channel.connect(
                        reconnect=True,
                        self_deaf=entry["self_deaf"],
                        self_mute=entry["self_mute"],
                    )
                await message.reply(f"دخلت {target_channel.mention}")
            except Exception as exc:
                await message.reply(f"تعذر الدخول: {exc}")

        elif command == "!خروج":
            vc = discord.utils.get(client.voice_clients, guild=message.guild)
            if vc and vc.is_connected():
                state["manual_disconnect"] = True
                state["channel_id"] = None
                await vc.disconnect(force=True)
                await message.reply("طلعت من الفويس.")
            else:
                await message.reply("لست متصلاً بأي روم صوتي.")

    while True:
        try:
            await client.start(entry["token"])
        except Exception as exc:
            print(f"[Bot #{index + 1}] فشل التشغيل: {exc}")
            await asyncio.sleep(10)


async def start_health_server() -> web.AppRunner:
    async def health(_request: web.Request) -> web.Response:
        return web.Response(text="OK")

    app = web.Application()
    app.router.add_get("/", health)
    app.router.add_get("/health", health)

    runner = web.AppRunner(app)
    await runner.setup()
    port = int(os.getenv("PORT", "10000"))
    site = web.TCPSite(runner, "0.0.0.0", port)
    await site.start()
    print(f"[HTTP] Health server يعمل على المنفذ {port}")
    return runner


async def main() -> None:
    entries = load_bot_entries()
    if not entries:
        raise RuntimeError("لم يتم العثور على أي توكنات في MUSIC_TOKENS أو BOT_TOKENS أو config.json.")

    runner = await start_health_server()
    try:
        tasks = []
        for idx, entry in enumerate(entries):
            tasks.append(asyncio.create_task(run_single_bot(entry, idx)))
            await asyncio.sleep(2)
        await asyncio.gather(*tasks)
    finally:
        await runner.cleanup()


if __name__ == "__main__":
    asyncio.run(main())
