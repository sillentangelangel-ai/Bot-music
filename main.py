import asyncio
import json
import os
from aiohttp import web
import discord

ACTIVE_CLIENTS: list[dict] = []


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


async def join_channel_for_bot(
    client: discord.Client,
    state: dict,
    entry: dict,
    target_channel: discord.VoiceChannel | discord.StageChannel,
) -> tuple[bool, str]:
    guild = target_channel.guild
    try:
        state["manual_disconnect"] = False
        state["channel_id"] = target_channel.id
        vc = discord.utils.get(client.voice_clients, guild=guild)
        if vc and vc.is_connected():
            if vc.channel and vc.channel.id != target_channel.id:
                await vc.move_to(target_channel)
        else:
            await target_channel.connect(
                reconnect=True,
                self_deaf=entry["self_deaf"],
                self_mute=entry["self_mute"],
            )
        return True, f"{client.user}: دخل {target_channel.mention}"
    except Exception as exc:
        err = str(exc)
        if "davey" in err.lower():
            return False, f"{client.user}: تعذر الدخول (نقص مكتبة davey الصوتية)"
        return False, f"{client.user}: تعذر الدخول ({err})"


async def leave_channel_for_bot(client: discord.Client, state: dict, guild: discord.Guild) -> tuple[bool, str]:
    vc = discord.utils.get(client.voice_clients, guild=guild)
    if vc and vc.is_connected():
        state["manual_disconnect"] = True
        state["channel_id"] = None
        await vc.disconnect(force=True)
        return True, f"{client.user}: خرج"
    return False, f"{client.user}: غير متصل"


async def connect_voice(
    client: discord.Client,
    state: dict,
    entry: dict,
) -> None:
    guild_id = entry["guild_id"]
    if not guild_id or not state["channel_id"]:
        return

    while not client.is_closed():
        if state["manual_disconnect"] or not state["channel_id"]:
            await asyncio.sleep(5)
            continue
        try:
            guild = client.get_guild(guild_id) or await client.fetch_guild(guild_id)
            channel = guild.get_channel(state["channel_id"]) or await guild.fetch_channel(state["channel_id"])

            if not isinstance(channel, (discord.VoiceChannel, discord.StageChannel)):
                return

            vc = discord.utils.get(client.voice_clients, guild=guild)
            if vc is None or not vc.is_connected():
                ok, msg = await join_channel_for_bot(client, state, entry, channel)
                print(msg)
            elif vc.channel and vc.channel.id != channel.id:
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


def resolve_target_channel(
    message: discord.Message,
    parts: list[str],
) -> discord.VoiceChannel | discord.StageChannel | None:
    assert message.guild is not None
    if len(parts) >= 2 and parts[1].isdigit():
        fetched = message.guild.get_channel(int(parts[1]))
        if isinstance(fetched, (discord.VoiceChannel, discord.StageChannel)):
            return fetched
    if isinstance(message.author, discord.Member) and message.author.voice and message.author.voice.channel:
        ch = message.author.voice.channel
        if isinstance(ch, (discord.VoiceChannel, discord.StageChannel)):
            return ch
    return None


async def run_single_bot(entry: dict, index: int, is_leader: bool) -> None:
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
    ACTIVE_CLIENTS.append({
        "client": client,
        "state": state,
        "entry": entry,
        "index": index,
    })

    @client.event
    async def on_ready() -> None:
        print(f"[Bot #{index + 1}] جاهز: {client.user} ({client.user.id})")
        client.loop.create_task(connect_voice(client, state, entry))

    @client.event
    async def on_voice_state_update(
        member: discord.Member,
        before: discord.VoiceState,
        after: discord.VoiceState,
    ) -> None:
        if not client.user or member.id != client.user.id:
            return
        if after.channel is None and not state["manual_disconnect"] and state["channel_id"]:
            print(f"[{client.user}] خرج من الفويس؛ إعادة المحاولة...")
            await asyncio.sleep(3)
            await connect_voice(client, state, entry)

    @client.event
    async def on_message(message: discord.Message) -> None:
        if message.author.bot or not message.guild:
            return

        content = message.content.strip()
        mention_cmd = extract_mention_command(message, client.user)

        # تحكم ببوت واحد عبر المنشن
        if mention_cmd:
            parts = mention_cmd.split()
            command = parts[0]

            if command == "!دخول":
                target_channel = resolve_target_channel(message, parts)
                if not target_channel:
                    await message.reply("ادخل روم صوتي أولاً أو أرسل آيدي الفويس بعد الأمر.")
                    return
                _, msg = await join_channel_for_bot(client, state, entry, target_channel)
                await message.reply(msg)

            elif command == "!خروج":
                _, msg = await leave_channel_for_bot(client, state, message.guild)
                await message.reply(msg)
            return

        # أوامر جماعية ينفذها البوت القائد فقط حتى لا تتكرر الردود
        if not is_leader:
            return

        parts = content.split()
        if not parts:
            return
        command = parts[0]

        if command == "!دخول":
            target_channel = resolve_target_channel(message, parts)
            if not target_channel:
                await message.reply("ادخل روم صوتي أولاً أو أرسل: `!دخول <channel_id>`")
                return

            async def _join_item(item: dict) -> str:
                guild = item["client"].get_guild(target_channel.guild.id)
                if not guild:
                    return f"{item['client'].user}: السيرفر غير متاح"
                ch = guild.get_channel(target_channel.id)
                if not isinstance(ch, (discord.VoiceChannel, discord.StageChannel)):
                    return f"{item['client'].user}: الروم غير متاح"
                _, msg = await join_channel_for_bot(item["client"], item["state"], item["entry"], ch)
                return msg

            coros = []
            for i, item in enumerate(ACTIVE_CLIENTS):
                async def _delayed(it=item, delay=i * 0.35):
                    await asyncio.sleep(delay)
                    return await _join_item(it)
                coros.append(_delayed())

            results = await asyncio.gather(*coros)
            ok_count = sum(1 for r in results if "دخل " in r)
            summary = "\n".join(results[:10])
            if len(results) > 10:
                summary += f"\n... و {len(results) - 10} بوتات إضافية"
            await message.reply(f"نتيجة الدخول الجماعي ({ok_count}/{len(results)}):\n{summary}")

        elif command == "!خروج":
            results = await asyncio.gather(*(
                leave_channel_for_bot(item["client"], item["state"], message.guild)
                for item in ACTIVE_CLIENTS
            ))
            msgs = [msg for _, msg in results]
            await message.reply("نتيجة الخروج الجماعي:\n" + "\n".join(msgs[:10]))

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
            tasks.append(asyncio.create_task(run_single_bot(entry, idx, is_leader=(idx == 0))))
            await asyncio.sleep(2)
        await asyncio.gather(*tasks)
    finally:
        await runner.cleanup()


if __name__ == "__main__":
    asyncio.run(main())
