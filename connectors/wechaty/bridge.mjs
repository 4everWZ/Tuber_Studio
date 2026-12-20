import { createHash, randomUUID, timingSafeEqual } from "node:crypto";
import { createServer } from "node:http";
import { openJournal } from "./journal.mjs";

const id = value => typeof value === "string" && /^[^\s\x00-\x1f\x7f]{1,256}$/u.test(value);
const voiceCaps = ["voice_direct", "voice_group"];
const receiveVoiceCaps = ["receive_voice_direct", "receive_voice_group"];
const mediaCaps = ["image_direct", "image_group", "gif_direct", "gif_group", ...voiceCaps];
const allowed = new Set([...mediaCaps, ...receiveVoiceCaps, "direct", "group", "mentions", "unmentioned", "mention_send",
  "proactive_direct", "proactive_group", "readback"]);
const routes = new Set(["/v1/connect", "/v1/poll", "/v1/voice", "/v1/send", "/v1/readback", "/v1/logout"]);
const rejected = {state:"rejected"};
const uncertain = {state:"uncertain"};
const imageLimit = 8 * 1024 * 1024;
const voiceLimit = 5 * 1024 * 1024;

function silkVoice(voice, FileBox) {
  const bytes = decodeBytes(voice, voiceLimit);
  if (!bytes) return;
  const offset = bytes[0] === 2 ? 1 : 0;
  if (bytes.length <= offset + 11 || bytes.toString("latin1", offset, offset + 9) !== "#!SILK_V3") return;
  try {
    const box = FileBox.fromBuffer(bytes, "voice.sil");
    box.mimeType = "audio/silk";
    box.metadata = {voiceLength:voice.duration_ms};
    if (box.mimeType === "audio/silk" && box.metadata.voiceLength === voice.duration_ms) return box;
  } catch {
    // A FileBox without native voice metadata support cannot send a voice note.
  }
}

function decodeBytes({data, sha256}, limit) {
  if (typeof data !== "string" || !data || data.length > 4 * Math.ceil(limit / 3)) return;
  const bytes = Buffer.from(data, "base64");
  if (bytes.length > limit || bytes.toString("base64") !== data ||
      createHash("sha256").update(bytes).digest("hex") !== sha256) return;
  return bytes;
}

function decodeImage(image) {
  const bytes = decodeBytes(image, imageLimit);
  if (!bytes) return;
  const {mime} = image;
  if (mime === "image/png" && bytes.subarray(0,8).toString("hex") === "89504e470d0a1a0a") return bytes;
  if (mime === "image/jpeg" && bytes.subarray(0,3).toString("hex") === "ffd8ff") return bytes;
  if (mime === "image/gif" && ["GIF87a","GIF89a"].includes(bytes.subarray(0,6).toString("latin1"))) return bytes;
}

// Attach only after the proprietor has authenticated the dedicated Weixin account.
export function createBridgeSession(bot, {
  accountId, token, port = 17851, database, capabilities = [], verifyReceipt, FileBox, verifyImageReceipt,
  verifyVoiceReceipt,
}) {
  const caps = new Set(capabilities);
  const receiveVoice = receiveVoiceCaps.some(cap => caps.has(cap));
  const sendVoice = voiceCaps.some(cap => caps.has(cap));
  const online = () => bot.isLoggedIn === true && bot.currentUser?.id === accountId;
  if (!id(accountId) || !online() || !database || typeof token !== "string"
      || !/^[a-zA-Z0-9_-]{43,128}$/.test(token) || !Number.isInteger(port) || port < 0 || port > 65535
      || (mediaCaps.some(cap => caps.has(cap)) && typeof FileBox?.fromBuffer !== "function")
      || ((sendVoice || receiveVoice) && !Number.isInteger(bot.Message?.Type?.Audio))
      || (receiveVoice && typeof bot.Message.find !== "function")
      || [...voiceCaps, ...receiveVoiceCaps].some(cap => caps.has(cap) && !caps.has(cap.split("_").at(-1)))
      || [...caps].some(cap => !allowed.has(cap)) || (caps.has("readback") && typeof verifyReceipt !== "function")) {
    throw new Error("Invalid Wechaty identity or bridge configuration");
  }
  const journal = openJournal(database, token, accountId);
  const authorization = Buffer.from("Bearer " + token);
  let failed = false;
  function invalidate() {
    try { journal.reset(); }
    catch { failed = true; }
  }
  function active(session) {
    if (failed) return false;
    if (!online()) {
      invalidate();
      return false;
    }
    return Boolean(session && journal.session() === session);
  }

  function inbound(message) {
    if (!message || message.self()) return;
    const type = message.type();
    const voice = receiveVoice && type === bot.Message.Type.Audio;
    if (!voice && type !== bot.Message.Type.Text) return;
    const room = message.room();
    const scope = room ? "group" : "direct";
    if (voice && !caps.has("receive_voice_" + scope)) return;
    const author = message.talker();
    const peer = room ? room.id : author.id;
    if (!caps.has(scope) || !id(author?.id) || author.id === accountId || !id(peer) || !id(message.id)) return;
    if (!room && (message.listener()?.id !== accountId || author.friend() !== true)) return;
    // Some puppets derive mentionSelf() from display names. Only use the native ID list.
    const mentioned = !!room && Array.isArray(message.payload?.mentionIdList)
      && message.payload.mentionIdList.includes(accountId);
    if (room && !caps.has(mentioned ? "mentions" : "unmentioned")) return;
    const text = voice ? "" : message.text();
    if (!voice && (typeof text !== "string" || text.length > 20000 || !text.trim())) return;
    const at = message.date().getTime() / 1000;
    if (!Number.isFinite(at) || at <= 0) return;
    const kind = author.type?.();
    const types = bot.Contact.Type;
    const origin = kind != null && kind === types?.Individual ? (room ? "group" : "user")
      : kind != null && kind === types?.Official ? "service" : "unknown";
    if (origin === "service" || origin === "unknown") {
      return {id:message.id, kind:"message", scope, peer, sender:author.id, source_kind:origin, at, text:""};
    }
    return {id:message.id, kind:"message", scope, peer, sender:author.id, source_kind:origin, name:(author.name() || "").slice(0,256),
      text, voice:voice || undefined, at, mentioned, forwarded:!!message.payload?.forwarded || !!message.payload?.quote};
  }
  function receive(message) {
    if (!active(journal.session())) return;
    const event = inbound(message);
    if (event) journal.push(event);
  }

  // Fetch only a native message already seen by this account and this bridge session.
  async function voiceData(session, sourceRef) {
    if (sourceRef?.account_id !== accountId) return;
    const {id:wire, scope, peer, sender} = sourceRef;
    if (!id(wire) || !id(peer) || !id(sender) || !caps.has("receive_voice_" + scope)) return;
    const source = journal.source({scope, peer, reply_to:wire});
    if (!source?.voice || source.sender !== sender) return;
    const message = await bot.Message.find({id:wire});
    const event = inbound(message);
    if (!event?.voice || event.id !== wire || event.scope !== scope || event.peer !== peer
        || event.sender !== sender || event.at !== source.at || event.forwarded !== source.forwarded
        || event.mentioned !== source.mentioned) return;
    const valid = () => active(session) && (scope === "group" ? !journal.departed(peer) : message.talker().friend() === true);
    if (!valid()) return;
    if (scope === "group" && (!(await message.room().has(bot.currentUser)) || !valid())) return;
    const file = await message.toFileBox();
    if (!valid() || file.size > voiceLimit) return;
    const bytes = await file.toBuffer();
    if (!valid() || !Buffer.isBuffer(bytes) || !bytes.length || bytes.length > voiceLimit) return;
    return bytes.toString("base64");
  }
  const membership = kind => (room, members, operator, date) => {
    if (!active(journal.session()) || !caps.has("group") || !id(room.id)
        || !members.some(member => member.id === accountId)) return;
    const at = date.getTime() / 1000;
    if (!Number.isFinite(at) || at <= 0) return;
    journal.push({id:kind + "-" + at, scope:"group", peer:room.id,
      sender:id(operator?.id) ? operator.id : accountId, kind, at});
  };

  async function send(session, message, check, disconnected) {
    const {scope, peer, text, mention, image, voice, reply_to: reply} = message;
    if (!["direct","group"].includes(scope) || !caps.has(scope) || !id(peer) || peer === accountId
        || !id(message.id) || typeof text !== "string" || text.length > 4000
        || (mention !== "" && !id(mention)) || (reply !== "" && !id(reply)) || message.quote !== false) {
      return rejected;
    }
    let content = text;
    if (voice !== undefined) {
      if (!voice || image !== undefined || text || mention || !caps.has("voice_" + scope)
          || voice.codec !== "silk" || !Number.isInteger(voice.duration_ms) || voice.duration_ms < 1
          || voice.duration_ms > 60000 || !/^[a-f0-9]{64}$/.test(voice.sha256)) return rejected;
      if (!check) {
        content = silkVoice(voice, FileBox);
        if (!content) return rejected;
      }
    } else if (image !== undefined) {
      if (!image || text || mention || !id(image.meme_id) || !/^[a-f0-9]{64}$/.test(image.sha256)
          || !caps.has((image.mime === "image/gif" ? "gif_" : "image_") + scope)) return rejected;
      if (!check) {
        const bytes = decodeImage(image);
        if (!bytes) return rejected;
        const ext = image.mime === "image/jpeg" ? "jpg" : image.mime.slice(6);
        content = FileBox.fromBuffer(bytes, "image." + ext);
        if (!content || typeof content !== "object") return rejected;
      }
    } else if (!text.trim()) return rejected;
    const previous = journal.attempt(message, false);
    if (check) {
      if (!previous) return uncertain;
      if (!caps.has("readback") || previous.state !== "accepted" || !previous.receipt) return previous;
      const verify = voice ? verifyVoiceReceipt : image ? verifyImageReceipt : verifyReceipt;
      if (typeof verify !== "function") return previous;
      const proof = await verify({accountId, scope, peer, text, mention, image, voice, receipt:previous.receipt});
      if (proof === true && active(session)) {
        return journal.finish(message.id, {...previous, state:"verified"});
      }
      return previous;
    }
    if (previous) return previous;
    const source = reply && journal.source(message);
    if (reply ? source?.kind !== "message" : !caps.has("proactive_" + scope)) return rejected;
    const group = scope === "group";
    const target = await (group ? bot.Room : bot.Contact).find({id:peer});
    if (!active(session) || target?.id !== peer) return rejected;
    const extra = [];
    if (mention) {
      if (!group || !caps.has("mention_send") || mention !== source?.sender) return rejected;
      const contact = await bot.Contact.find({id:mention});
      if (contact?.id !== mention || !(await target.has(contact))) return rejected;
      extra.push(contact);
    }
    if (group ? !(await target.has(bot.currentUser)) : target.friend() !== true) return rejected;
    if (disconnected() || !active(session) || (group && journal.departed(peer))) return rejected;
    const duplicate = journal.attempt(message, true);
    if (duplicate) return duplicate;
    try {
      const result = await target.say(content, ...extra);
      if (!active(session) || !id(result?.id) || result.self() !== true
          || (voice && result.type?.() !== bot.Message.Type.Audio)
          || (group ? result.room()?.id !== peer : result.room() || result.listener()?.id !== peer)) {
        return uncertain;
      }
      return journal.finish(message.id, {state:"accepted", receipt:result.id});
    } catch {
      return uncertain;
    }
  }

  async function handle(req, res) {
    function done(status, body = {}) {
      res.writeHead(status, {"Content-Type":"application/json", "Cache-Control":"no-store"});
      res.end(JSON.stringify(body));
    }
    const auth = Buffer.from(req.headers.authorization || "");
    if (req.method !== "POST" || !routes.has(req.url) || req.headers.origin
        || auth.length !== authorization.length || !timingSafeEqual(auth, authorization)) return done(403);
    const limit = 65536 + (req.url === "/v1/send" && mediaCaps.some(cap => caps.has(cap))
      ? 4 * Math.ceil(Math.max(imageLimit, voiceLimit) / 3) : 0);
    const chunks = [];
    let length = 0;
    for await (const chunk of req) {
      length += chunk.length;
      if (length > limit) return done(413);
      chunks.push(chunk);
    }
    const body = JSON.parse(Buffer.concat(chunks).toString());
    if (failed) return done(503);
    if (!online()) {
      invalidate();
      return done(401);
    }
    if (body.account_id !== accountId) return done(401);
    const response = {account_id:accountId};
    if (req.url === "/v1/connect") {
      const session = randomUUID();
      journal.reset(session);
      return done(200, {...response, session, capabilities:[...caps]});
    }
    const {session} = body;
    if (!active(session)) return done(401);
    if (req.url === "/v1/logout") {
      invalidate();
      return done(failed ? 503 : 200, response);
    }
    if (req.url === "/v1/poll") {
      const cursor = Number(body.cursor);
      if (!Number.isSafeInteger(cursor) || cursor < 0) return done(400);
      return done(200, {...response, ...journal.batch(cursor)});
    }
    if (req.url === "/v1/voice") {
      const data = await voiceData(session, body.source);
      return active(session) ? done(200, {...response, data}) : done(401);
    }
    const result = await send(session, body.message, req.url === "/v1/readback", () => res.destroyed);
    return active(session) ? done(200, {...response, ...result}) : done(401);
  }
  const listeners = [
    ["message", receive], ["room-join", membership("joined")], ["room-leave", membership("left")],
    ["logout", invalidate], ["login", invalidate],
  ].map(([event, listener]) => [event, (...args) => {
    try { listener(...args); }
    catch { failed = true; }
  }]);
  for (const [event, listener] of listeners) bot.on(event, listener);
  return {
    handle(req, res) {
      handle(req,res).catch(() => {
        if (!res.headersSent) res.writeHead(500, {"Content-Type":"application/json"});
        res.end("{}");
      });
    },
    close({reset = false} = {}) {
      for (const [event, listener] of listeners) bot.off(event, listener);
      if (reset) invalidate();
      failed = true;
      journal.close();
    },
  };
}

export async function attachWechaty(bot, options) {
  const bridge = createBridgeSession(bot, options);
  const server = createServer(bridge.handle);
  try {
    await new Promise((resolve,reject) => {
      server.once("error", reject);
      server.listen(options.port ?? 17851, "127.0.0.1", resolve);
    });
  } catch (error) {
    server.close();
    bridge.close();
    throw error;
  }
  return {
    port:server.address().port,
    async close() {
      await new Promise(resolve => server.close(resolve));
      bridge.close();
    },
  };
}
