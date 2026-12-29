const http = require("http");
const { Client, GatewayIntentBits } = require("discord.js");
const {
  joinVoiceChannel,
  createAudioPlayer,
  createAudioResource,
  AudioPlayerStatus,
  VoiceConnectionStatus,
  entersState,
  NoSubscriberBehavior,
} = require("@discordjs/voice");
const prism = require("prism-media");
const sodium = require("libsodium-wrappers");

const PREFIX = "!";
const PORT = process.env.PORT || 10000;

// سيرفر HTTP لإبقاء Render Web Service حياً
http
  .createServer((req, res) => {
    res.writeHead(200, { "Content-Type": "text/plain" });
    res.end("OK");
  })
  .listen(PORT, "0.0.0.0", () => {
    console.log(`Health server listening on ${PORT}`);
  });

function parseTokens() {
  const raw = process.env.MUSIC_TOKENS || process.env.DISCORD_TOKEN || "";
  return raw
    .split(/[\n,]+/)
    .map((t) => t.trim())
    .filter(Boolean);
}

function isValidUrl(value) {
  try {
    const u = new URL(value);
    return u.protocol === "http:" || u.protocol === "https:";
  } catch {
    return false;
  }
}

function createFfmpegStream(url) {
  const ffmpeg = new prism.FFmpeg({
    args: [
      "-reconnect",
      "1",
      "-reconnect_streamed",
      "1",
      "-reconnect_delay_max",
      "5",
      "-i",
      url,
      "-analyzeduration",
      "0",
      "-loglevel",
      "0",
      "-f",
      "s16le",
      "-ar",
      "48000",
      "-ac",
      "2",
    ],
  });
  return ffmpeg;
}

function createBot(token, index) {
  const client = new Client({
    intents: [
      GatewayIntentBits.Guilds,
      GatewayIntentBits.GuildMessages,
      GatewayIntentBits.MessageContent,
      GatewayIntentBits.GuildVoiceStates,
    ],
  });

  const sessions = new Map();

  function getSession(guildId) {
    if (!sessions.has(guildId)) {
      const player = createAudioPlayer({
        behaviors: { noSubscriber: NoSubscriberBehavior.Pause },
      });
      sessions.set(guildId, {
        connection: null,
        player,
        queue: [],
        textChannel: null,
        playing: false,
      });
    }
    return sessions.get(guildId);
  }

  async function ensureConnection(message, session) {
    const voiceChannel = message.member?.voice?.channel;
    if (!voiceChannel) {
      await message.reply("ادخل روم صوتي أولاً.");
      return null;
    }

    let connection = session.connection;
    if (!connection || connection.state.status === VoiceConnectionStatus.Destroyed) {
      connection = joinVoiceChannel({
        channelId: voiceChannel.id,
        guildId: message.guild.id,
        adapterCreator: message.guild.voiceAdapterCreator,
        selfDeaf: true,
      });

      connection.on("stateChange", async (_, newState) => {
        if (newState.status === VoiceConnectionStatus.Disconnected) {
          try {
            await Promise.race([
              entersState(connection, VoiceConnectionStatus.Signalling, 5_000),
              entersState(connection, VoiceConnectionStatus.Connecting, 5_000),
            ]);
          } catch {
            if (connection.state.status !== VoiceConnectionStatus.Destroyed) {
              connection.destroy();
            }
          }
        }
      });

      connection.subscribe(session.player);
      session.connection = connection;
    }

    try {
      await entersState(connection, VoiceConnectionStatus.Ready, 15_000);
    } catch {
      await message.reply("تعذر تثبيت الاتصال بالروم الصوتي.");
      return null;
    }

    return connection;
  }

  function playNext(guildId) {
    const session = getSession(guildId);
    const nextItem = session.queue.shift();

    if (!nextItem) {
      session.playing = false;
      return;
    }

    session.playing = true;
    const pcm = createFfmpegStream(nextItem.url);
    const resource = createAudioResource(pcm, {
      inputType: prism.opus ? "raw" : "raw",
    });

    session.player.play(resource);
    if (session.textChannel) {
      session.textChannel.send(`جاري التشغيل: ${nextItem.label}`).catch(() => {});
    }
  }

  client.once("ready", () => {
    console.log(`[Bot ${index + 1}] Logged in as ${client.user.tag}`);

    for (const [, session] of sessions) {
      session.player.removeAllListeners();
    }
  });

  client.on("messageCreate", async (message) => {
    if (message.author.bot || !message.guild) return;
    if (!message.content.startsWith(PREFIX)) return;

    const args = message.content.slice(PREFIX.length).trim().split(/\s+/);
    const command = (args.shift() || "").toLowerCase();
    const guildId = message.guild.id;
    const session = getSession(guildId);
    session.textChannel = message.channel;

    // ربط حدث الانتهاء مرة واحدة لكل جلسة
    if (!session.bound) {
      session.bound = true;
      session.player.on(AudioPlayerStatus.Idle, () => {
        playNext(guildId);
      });
      session.player.on("error", (err) => {
        console.error(`[Bot ${index + 1}] Player error:`, err.message);
        if (session.textChannel) {
          session.textChannel.send("صار خطأ أثناء تشغيل المقطع.").catch(() => {});
        }
        playNext(guildId);
      });
    }

    if (command === "دخول" || command === "join") {
      const conn = await ensureConnection(message, session);
      if (!conn) return;
      return message.reply(`دخلت الروم: **${message.member.voice.channel.name}**`);
    }

    if (command === "ش" || command === "play") {
      const target = args[0];
      if (!target || !isValidUrl(target)) {
        return message.reply(
          "اكتب رابط صوتي أو بث مباشر بعد `!ش` (مثال: `!ش https://example.com/audio.mp3`)."
        );
      }

      const conn = await ensureConnection(message, session);
      if (!conn) return;

      session.queue.push({ url: target, label: target });

      if (!session.playing) {
        await message.reply("تمت الإضافة وبدأ التشغيل.");
        playNext(guildId);
      } else {
        await message.reply(`تمت الإضافة للقائمة (الدور: ${session.queue.length}).`);
      }
    }

    if (command === "تخطي" || command === "skip") {
      if (!session.playing) return message.reply("ما فيه مقطع شغال حالياً.");
      session.player.stop();
      return message.reply("تم التخطي.");
    }

    if (command === "توقيف" || command === "stop") {
      session.queue = [];
      session.playing = false;
      session.player.stop(true);
      if (session.connection && session.connection.state.status !== VoiceConnectionStatus.Destroyed) {
        session.connection.destroy();
      }
      session.connection = null;
      return message.reply("تم الإيقاف والخروج من الروم.");
    }
  });

  return client.login(token);
}

async function main() {
  await sodium.ready;
  const tokens = parseTokens();
  if (!tokens.length) {
    console.error("MUSIC_TOKENS (or DISCORD_TOKEN) is missing");
    process.exit(1);
  }

  await Promise.all(tokens.map((token, idx) => createBot(token, idx)));
}

main().catch((err) => {
  console.error("Fatal error:", err);
  process.exit(1);
});
