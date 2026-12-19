import assert from "node:assert/strict";
import { EventEmitter, once } from "node:events";
import { mkdtempSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { test } from "node:test";
import { setTimeout as delay } from "node:timers/promises";
import { pairingServer } from "./pairing.mjs";

async function fixture(t, ttlMs) {
  const directory = mkdtempSync(join(tmpdir(), "wechat-pair-"));
  const bots = [];
  function build() {
    const bot = Object.assign(new EventEmitter(), {
      async start() { this.emit("scan", "https://login.weixin.qq.com/l/example"); },
      async stop() { this.stopped = true; },
      login(id) {
        this.currentUser = {id, name:() => "Fixture"};
        this.isLoggedIn = true;
        this.emit("login", this.currentUser);
      },
      Message:{Type:{Text:7}},
    });
    bots.push(bot);
    return bot;
  }
  const host = pairingServer({build, directory, secret:Buffer.alloc(32), capabilities:["direct"], ttlMs});
  host.server.listen(0, "127.0.0.1");
  await once(host.server, "listening");
  t.after(async () => {
    await host.shutdown();
    rmSync(directory, {recursive:true, force:true});
  });
  async function post(path, body = {}, token = "", status = 200) {
    const res = await fetch("http://127.0.0.1:" + host.server.address().port + path, {
      method:"POST", headers:{Authorization:"Bearer " + token}, body:JSON.stringify(body),
    });
    assert.equal(res.status, status);
    return res.json();
  }
  return {bots, post};
}

test("idle until requested; no grants or bridge token until explicit identity confirmation", async t => {
  const {bots, post} = await fixture(t);
  assert.deepEqual(await post("/health"), {state:"idle"});
  assert.equal(bots.length, 0);
  const {ticket, qr} = await post("/pair");
  assert.equal(qr, "https://login.weixin.qq.com/l/example");
  await post("/pair", {ticket:"stale"}, "", 409);
  await post("/cancel", {ticket:"other"}, "", 409);
  bots[0].login("account");
  const pending = await post("/pair", {ticket});
  assert.equal(pending.name, "Fixture");
  assert.ok(pending.confirm && !pending.token && !pending.qr);
  await post("/v1/connect", {}, "", 401);
  const body = {ticket, confirm:pending.confirm};
  const paired = await post("/pair", body);
  const peer = {account_id:paired.account_id};
  await post("/v1/connect", peer, "bad-token", 403);
  const ready = await post("/v1/connect", peer, paired.token);
  assert.deepEqual(ready.capabilities, ["direct"]);
  assert.deepEqual(await post("/health"), {state:"connected"});
  const source = {id:"friend", friend:() => true, name:() => "Friend"};
  bots[0].emit("message", {id:"message-id", self:() => false, talker:() => source, room:() => null,
    listener:() => bots[0].currentUser, date:() => new Date(), text:() => "synthetic", type:() => 7});
  const poll = {...peer, session:ready.session, cursor:""};
  const {events} = await post("/v1/poll", poll, paired.token);
  assert.equal(events[0].text, "synthetic");
  bots[0].login("different");
  await post("/v1/poll", poll, paired.token, 401);
  assert.deepEqual(await post("/health"), {state:"idle"});
  assert.ok(bots[0].stopped);
});

test("cancel and expiry discard QR state, reject late callbacks and allow a fresh pairing", async t => {
  const {bots, post} = await fixture(t, 120);
  const first = await post("/pair");
  await post("/cancel", {ticket:first.ticket});
  const second = await post("/pair");
  assert.notEqual(second.ticket, first.ticket);
  bots[0].login("stale");
  assert.equal((await post("/health")).state, "pending");
  await delay(160);
  assert.equal((await post("/health")).state, "idle");
  assert.ok(bots.every(bot => bot.stopped));
  await post("/pair", {ticket:second.ticket}, "", 409);
});
