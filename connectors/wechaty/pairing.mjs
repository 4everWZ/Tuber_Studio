// Only the shared, private Unix socket can open a pairing. No browser or TCP listener.
import { createHmac, randomBytes } from "node:crypto";
import { createServer } from "node:http";
import { join } from "node:path";
import { setTimeout as delay } from "node:timers/promises";
import { createBridgeSession } from "./bridge.mjs";

const nonce = () => randomBytes(32).toString("base64url");

export function pairingServer({build, directory, secret, capabilities, FileBox, waitMs = 3500, ttlMs = 180000}) {
  let current;
  let stopping;

  async function stop(state) {
    if (!state || current !== state) return;
    current = undefined;
    clearTimeout(state.timer);
    state.bridge?.close({reset:true});
    state.notify();
    stopping = Promise.resolve().then(() => state.bot.stop());
    try { await stopping; } finally { stopping = undefined; }
  }

  function start() {
    const bot = build();
    const state = {bot, ticket:nonce(), qr:""};
    current = state;
    state.changed = new Promise(resolve => { state.notify = resolve; });
    state.timer = setTimeout(() => { void stop(state).catch(() => {}); }, ttlMs);
    state.timer.unref();
    const end = () => { void stop(state).catch(() => {}); };
    bot.on("scan", qr => {
      if (current !== state) return;
      if (state.account || typeof qr !== "string" || qr.length > 1024 ||
          !/^https:\/\/login\.(?:weixin\.qq\.com|wechat\.com)\/l\/[\w=.-]+$/.test(qr)) return end();
      state.qr = qr;
      state.notify();
    });
    bot.on("login", user => {
      if (current !== state) return;
      if (state.account || !user?.id || user.id !== bot.currentUser?.id) return end();
      state.account = user.id;
      state.confirm = nonce();
      state.qr = "";
      state.notify();
    });
    bot.on("logout", end);
    bot.on("error", end);
    Promise.resolve().then(() => bot.start()).catch(end);
    return state;
  }

  async function control(body, cancel) {
    if (cancel) {
      if (!current) return [200, {}];
      if (body.ticket !== current.ticket) return [409, {}];
      await stop(current);
      return [200, {}];
    }
    if (stopping) return [503, {}];
    if (body.ticket ? body.ticket !== current?.ticket : current !== undefined) return [409, {}];
    const state = current ?? start();
    await Promise.race([state.changed, delay(waitMs, null, {ref:false})]);
    if (state !== current) return [410, {}];
    const pending = {ticket:state.ticket, qr:state.qr};
    if (!state.account) return [200, pending];
    if (!state.bot.isLoggedIn || state.account !== state.bot.currentUser?.id) return [410, {}];
    if (body.confirm !== state.confirm) {
      return [200, {...pending, confirm:state.confirm, name:state.bot.currentUser.name().slice(0,64)}];
    }
    if (!state.bridge) {
      const accountId = state.account;
      const digest = createHmac("sha256", secret).update(accountId).digest("base64url");
      state.token = createHmac("sha256", secret).update("bridge:" + accountId).digest("base64url");
      state.bridge = createBridgeSession(state.bot, {
        accountId, token:state.token, capabilities, FileBox, database:join(directory, digest + ".sqlite3"),
      });
    }
    return [200, {...pending, account_id:state.account, token:state.token}];
  }

  const server = createServer(async (req,res) => {
    const done = (status, body = {}) => {
      res.writeHead(status, {"Content-Type":"application/json", "Cache-Control":"no-store"});
      res.end(JSON.stringify(body));
    };
    if (req.method !== "POST" || req.headers.origin) return done(403);
    if (req.url === "/health") return done(200, {state:current?.connected ? "connected" : current ? "pending" : "idle"});
    if (req.url.startsWith("/v1/")) {
      const state = current;
      if (!state?.bridge) return done(401);
      if (req.url === "/v1/connect") {
        res.once("finish", () => {
          if (res.statusCode === 200 && current === state) {
            clearTimeout(state.timer);
            state.connected = true;
          }
        });
      }
      return state.bridge.handle(req,res);
    }
    if (!["/pair","/cancel"].includes(req.url)) return done(404);
    try {
      const chunks = [];
      let n = 0;
      for await (const part of req) {
        if ((n += part.length) > 1024) return done(413);
        chunks.push(part);
      }
      const body = JSON.parse(Buffer.concat(chunks).toString());
      if (!body || typeof body !== "object" || Array.isArray(body)) return done(400);
      done(...await control(body, req.url === "/cancel"));
    } catch {
      done(503);
    }
  });
  return {server, shutdown:async () => {
    const closed = new Promise(resolve => server.close(resolve));
    await stop(current);
    await closed;
  }};
}
