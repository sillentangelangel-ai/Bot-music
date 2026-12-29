const http = require("http");
const { Client, GatewayIntentBits } = require("discord.js");
const { Shoukaku, Connectors } = require("shoukaku");

const PREFIX = "!";
const PORT = process.env.PORT || 10000;

http
  .createServer((req, res) => {
    res.writeHead(200, { "Content-Type": "text/plain" });
    res.end("OK");
  })
  .listen(PORT, "0.0.0.0", () => {
    console.log(`Health server listening on ${PORT}`);
  });

const Nodes = [
  {
    name: "MainNode",
    url: `${process.env.LAVALINK_HOST || "lava-v4.ajieblogs.eu.org"}:${
      process.env.LAVALINK_PORT || "443"
    }`,
    auth: process.env.LAVALINK_PASSWORD || "https://dsc.gg/ajidevserver",
    secure: (process.env.LAVALINK_SECURE || "true") === "true",
  },
];

function parseTokens() {
  const raw = process.env.MUSIC_TOKENS || process.env.DISCORD_TOKEN || "";
  return raw
    .split(/[\n,]+/)
    .map((t) => t.trim())
    .filter(Boolean);
}

function createMusicBot(token, index) {
  const client = new Client({
    intents: [
      GatewayIntentBits.Guilds,
      GatewayIntentBits.GuildMessages,
      GatewayIntentBits.MessageContent,
      GatewayIntentBits.GuildVoiceStates,
    ],
  });

  const shoukaku = new Shoukaku(new Connectors.DiscordJS(client), Nodes);
  const queues = new Map();

  shoukaku.on("ready", (name) =>
    console.log(`[Bot ${index + 1}] Lavalink node ready: ${name}`)
  );
  shoukaku.on("error", (name, err) =>
    console.error(`[Bot ${index + 1}] Lavalink node error [${name}]:`, err)
  );

  function getQueue(guildId) {
    const key = `${client.user?.id || index}:${guildId}`;
    if (!queues.has(key)) {
      queues.set(key, { tracks: [], player: null, textChannel: null });
    }
    return queues.get(key);
  }

  function getIdealNode() {
    for (const [, node] of shoukaku.nodes) {
      if (node.state === 2) return node;
    }
    return [...shoukaku.nodes.values()][0];
  }

  async function playNext(guildId) {
    const queue = getQueue(guildId);
    const nextTrack = queue.tracks.shift();
    if (!nextTrack || !queue.player) return;

    await queue.player.playTrack({ track: { encoded: nextTrack.encoded } });
    const title = nextTrack.info?.title || "Unknown";
    if (queue.textChannel) {
      queue.textChannel.send(`Playing: **${title}**`).catch(() => {});
    }
  }

  client.once("ready", () => {
    console.log(`[Bot ${index + 1}] Logged in as ${client.user.tag}`);
  });

  client.on("messageCreate", async (message) => {
    if (message.author.bot || !message.guild) return;
    if (!message.content.startsWith(PREFIX)) return;

    const args = message.content.slice(PREFIX.length).trim().split(/\s+/);
    const command = (args.shift() || "").toLowerCase();
    const guildId = message.guild.id;
    const queue = getQueue(guildId);
    queue.textChannel = message.channel;

    if (command === "دخول" || command === "join") {
      const voiceChannel = message.member?.voice?.channel;
      if (!voiceChannel) return message.reply("ادخل روم صوتي أولاً.");

      const node = getIdealNode();
      if (!node) return message.reply("لا يوجد سيرفر Lavalink متصل حالياً.");

      if (!queue.player) {
        queue.player = await shoukaku.joinVoiceChannel({
          guildId,
          channelId: voiceChannel.id,
          shardId: message.guild.shardId || 0,
          deaf: true,
        });

        queue.player.on("end", () => {
          playNext(guildId).catch(console.error);
        });
      }

      return message.reply(`دخلت الروم: **${voiceChannel.name}**`);
    }

    if (command === "ش" || command === "play") {
      const query = args.join(" ");
      if (!query) return message.reply("اكتب اسم المقطع أو الرابط بعد `!ش`.");

      const voiceChannel = message.member?.voice?.channel;
      if (!voiceChannel) return message.reply("ادخل روم صوتي أولاً.");

      const node = getIdealNode();
      if (!node) return message.reply("لا يوجد سيرفر Lavalink متصل حالياً.");

      if (!queue.player) {
        queue.player = await shoukaku.joinVoiceChannel({
          guildId,
          channelId: voiceChannel.id,
          shardId: message.guild.shardId || 0,
          deaf: true,
        });

        queue.player.on("end", () => {
          playNext(guildId).catch(console.error);
        });
      }

      const identifier = /^https?:\/\//.test(query) ? query : `ytsearch:${query}`;
      const res = await node.rest.resolve(identifier);

      let tracks = [];
      if (res?.loadType === "track" && res.data) {
        tracks = [res.data];
      } else if (res?.loadType === "search" && Array.isArray(res.data) && res.data.length) {
        tracks = [res.data[0]];
      } else if (res?.loadType === "playlist" && res.data?.tracks?.length) {
        tracks = res.data.tracks;
      }

      if (!tracks.length) return message.reply("تعذر العثور على المقطع.");

      const wasIdle = queue.tracks.length === 0 && !queue.player.track;
      queue.tracks.push(...tracks);

      if (wasIdle) {
        await playNext(guildId);
      } else {
        await message.reply(`تمت الإضافة للقائمة: **${tracks[0].info?.title || query}**`);
      }
    }

    if (command === "تخطي" || command === "skip") {
      if (!queue.player) return message.reply("البوت غير مشغّل حالياً.");
      await queue.player.stopTrack();
      return message.reply("تم التخطي.");
    }

    if (command === "توقيف" || command === "stop") {
      queue.tracks = [];
      if (queue.player) {
        await shoukaku.leaveVoiceChannel(guildId);
        queue.player = null;
      }
      return message.reply("تم الإيقاف والخروج من الروم.");
    }
  });

  return client.login(token);
}

async function main() {
  const tokens = parseTokens();
  if (!tokens.length) {
    console.error("MUSIC_TOKENS (or DISCORD_TOKEN) is missing");
    process.exit(1);
  }

  await Promise.all(tokens.map((token, idx) => createMusicBot(token, idx)));
}

main().catch((err) => {
  console.error("Fatal error:", err);
  process.exit(1);
});
