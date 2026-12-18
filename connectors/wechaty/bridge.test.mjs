import assert from "node:assert/strict";
import { createHash, randomBytes } from "node:crypto";
import { EventEmitter } from "node:events";
import { mkdirSync, mkdtempSync, readFileSync, rmSync } from "node:fs";
import { join } from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";
import { attachWechaty } from "./bridge.mjs";

const token = randomBytes(32).toString("base64url");
const config = {accountId:"self", token, database:":memory:", port:0,
  capabilities:["direct","group","mentions","unmentioned","mention_send","proactive_direct","proactive_group"]};
const outgoing = {id:"attempt", scope:"direct", peer:"friend", reply_to:"", mention:"", quote:false, text:"hi"};

function fixture() {
  const writes = [];
  const self = {id:"self"};
  const contact = {id:"friend", friend:() => true, name:() => "Aqua"};
  const room = {id:"room", has:async member => [self,contact].includes(member)};
  const bot = Object.assign(new EventEmitter(), {
    currentUser:self, isLoggedIn:true,
    Message:{Type:{Text:7}},
    Contact:{find:async () => contact},
    Room:{find:async () => room},
  });
  contact.say = room.say = async function (...args) {
    writes.push(args);
    return {id:"native-id", self:() => true, room:() => this === room ? room : undefined,
      listener:() => contact};
  };
  const incoming = {id:"event", talker:() => contact, listener:() => self, type:() => 7, date:() => new Date(),
    self:() => false, text:() => "secret-private-body", room:() => undefined};
  return {bot, contact, room, self, incoming, writes};
}

function client(port) {
  let session;
  return async (action, body = {}, auth = token, expected = 200) => {
    const response = await fetch("http://127.0.0.1:" + port + "/v1/" + action, {
      method:"POST", headers:{authorization:"Bearer " + auth},
      body:JSON.stringify({account_id:"self", session, ...body}),
    });
    assert.equal(response.status, expected);
    const result = await response.json();
    if (result.session) session = result.session;
    return result;
  };
}

test("dedicated login, filtering, mentions, unknown target and departed room", async t => {
  const {bot, incoming, room, self, contact, writes} = fixture();
  await assert.rejects(attachWechaty(bot, {...config,accountId:"wrong"}));
  const server = await attachWechaty(bot, config);
  t.after(() => server.close());
  const api = client(server.port);
  await api("connect", {}, "wrong", 403);
  await api("connect", {account_id:"other"}, token, 401);
  await api("connect");
  bot.emit("message", {...incoming, self:() => true});
  bot.emit("message", {...incoming, listener:() => contact});
  bot.emit("message", incoming);
  bot.emit("message", incoming);
  bot.emit("message", {...incoming, id:"room-text", room:() => room, text:() => "@Aqua"});
  bot.emit("message", {...incoming, id:"mention", room:() => room, payload:{mentionIdList:["self"]}});
  const batch = await api("poll", {cursor:""});
  assert.deepEqual(batch.events.map(e => [e.peer,e.mentioned]), [
    ["friend",false], ["room",false], ["room",true],
  ]);
  assert.deepEqual((await api("poll",{cursor:batch.cursor})).events, []);
  const message = {...outgoing, scope:"group", peer:"room", reply_to:"mention", mention:"friend"};
  assert.equal((await api("send", {message:{...message, peer:"wrong"}})).state, "rejected");
  assert.equal((await api("send", {message:{...message, mention:"other"}})).state, "rejected");
  assert.equal((await api("send", {message})).state, "accepted");
  assert.deepEqual(writes, [["hi",contact]]);
  bot.emit("room-leave",room,[self],contact,new Date());
  assert.equal((await api("poll",{cursor:batch.cursor})).events[0].kind, "left");
  const proactive = {...message, id:"after", reply_to:"", mention:""};
  assert.equal((await api("send",{message:proactive})).state, "rejected");
  bot.emit("room-join",room,[self],contact,new Date());
  assert.equal((await api("send",{message:proactive})).state, "accepted");
  bot.currentUser = contact;
  await api("poll",{cursor:""},token,401);
  bot.currentUser = self;
  await api("poll",{cursor:""},token,401);
});

test("durable inbox, single submission across restart, explicit verification and disconnect", async t => {
  const base = fileURLToPath(new URL("../../tmp/", import.meta.url));
  mkdirSync(base, {recursive:true});
  const dir = mkdtempSync(join(base, "wechaty-test-"));
  const {bot, incoming, writes} = fixture();
  const settings = {...config,database:join(dir,"bridge.sqlite"),
    capabilities:[...config.capabilities,"readback"],
    verifyReceipt:async proof => proof.receipt === "native-id" && proof.peer === "friend"};
  let server;
  t.after(async () => {
    if (server) await server.close();
    rmSync(dir, {recursive:true, force:true});
  });
  server = await attachWechaty(bot, settings);
  let api = client(server.port);
  const {session} = await api("connect");
  bot.emit("message", incoming);
  const message = {...outgoing, reply_to:incoming.id};
  assert.equal((await api("send",{message})).state,"accepted");
  await server.close();
  server = null;
  assert.ok(!readFileSync(settings.database).includes("secret-private-body"));
  server = await attachWechaty(bot,settings);
  api = client(server.port);
  assert.equal((await api("poll",{session,cursor:""})).events[0].id,incoming.id);
  assert.equal((await api("send",{session,message})).state,"accepted");
  assert.equal((await api("send",{session,message:{...message,text:"changed"}})).state,"rejected");
  assert.equal((await api("readback",{session,message})).state,"verified");
  assert.equal(writes.length,1);
  await api("logout",{session});
  await api("poll",{session,cursor:""},token,401);
});

test("void, disconnected and rejected sends never synthesize receipts", async t => {
  const {bot, contact, writes} = fixture();
  contact.say = async text => { writes.push(text); };
  const server = await attachWechaty(bot, config);
  t.after(() => server.close());
  const api = client(server.port);
  await api("connect");
  const replies = await Promise.all([api("send",{message:outgoing}),api("send",{message:outgoing})]);
  assert.ok(replies.every(result => result.state === "uncertain" && !result.receipt));
  assert.deepEqual(writes,["hi"]);
  contact.friend = () => false;
  assert.equal((await api("send",{message:{...outgoing,id:"stranger"}})).state,"rejected");
  bot.emit("logout");
  await api("send",{message:outgoing},token,401);
});

test("an authenticated account grants no implicit permissions", async t => {
  const {bot,incoming,writes} = fixture();
  const server = await attachWechaty(bot, {...config,capabilities:[]});
  t.after(() => server.close());
  const api = client(server.port);
  assert.deepEqual((await api("connect")).capabilities,[]);
  bot.emit("message",incoming);
  assert.deepEqual((await api("poll",{cursor:""})).events,[]);
  assert.equal((await api("send",{message:outgoing})).state,"rejected");
  assert.deepEqual(writes,[]);
});

test("a login transition during contact lookup cancels the external write", async t => {
  const {bot,contact,writes} = fixture();
  const server = await attachWechaty(bot,config);
  t.after(() => server.close());
  const api = client(server.port);
  await api("connect");
  bot.Contact.find = async () => {
    bot.emit("logout");
    return contact;
  };
  await api("send",{message:outgoing},token,401);
  assert.deepEqual(writes,[]);
});

test("FileBox media binds capability, scope, bytes and receipt independently of text", async t => {
  const {bot, writes} = fixture();
  const capabilities = [...config.capabilities, "gif_group", "image_direct", "readback"];
  const options = {...config, capabilities, verifyReceipt:async () => true};
  await assert.rejects(attachWechaty(bot, options));
  const FileBox = {fromBuffer:(bytes,name) => ({bytes,name})};
  const server = await attachWechaty(bot, {...options,FileBox});
  t.after(() => server.close());
  const api = client(server.port);
  await api("connect");
  const bytes = readFileSync(new URL("../../assets/whale/cheerful.gif",import.meta.url));
  const image = {meme_id:"registered",mime:"image/gif",data:bytes.toString("base64"),
    sha256:createHash("sha256").update(bytes).digest("hex")};
  const message = {...outgoing, text:"", scope:"group", peer:"room", image};
  for (const change of [{scope:"direct",peer:"friend"}, {text:"caption"}, {mention:"friend"},
    {image:{...image,data:"https://example.com/file.gif"}}, {image:{...image,sha256:"0".repeat(64)}}]) {
    assert.equal((await api("send",{message:{...message,...change}})).state,"rejected");
  }
  assert.deepEqual(writes,[]);
  assert.equal((await api("send",{message})).state,"accepted");
  assert.equal((await api("send",{message})).state,"accepted");
  assert.equal((await api("send",{message:{...message,image:{...image,meme_id:"other"}}})).state,"rejected");
  assert.equal((await api("readback",{message:{...message,image:{...image,data:undefined}}})).state,"accepted");
  assert.deepEqual(writes,[[{bytes,name:"image.gif"}]]);
});
