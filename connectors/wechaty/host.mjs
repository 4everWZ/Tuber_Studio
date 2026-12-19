import { existsSync, lstatSync, readFileSync, unlinkSync, writeFileSync } from "node:fs";
import { randomBytes } from "node:crypto";
import { join } from "node:path";
import { WechatyBuilder } from "wechaty";
import { PuppetWechat4u } from "wechaty-puppet-wechat4u";
import { FileBox } from "file-box";
import { pairingServer } from "./pairing.mjs";

process.umask(0o077);
process.chdir("/tmp");
const directory = "/var/lib/wechaty";
const socket = "/run/wechaty/control.sock";
const key = join(directory, "journal.key");
if (!existsSync(key)) writeFileSync(key, randomBytes(32), {flag:"wx", mode:0o600});
const secret = readFileSync(key);
if (secret.length !== 32) throw new Error("Invalid journal key");
if (existsSync(socket)) {
  if (!lstatSync(socket).isSocket()) throw new Error("Invalid socket path");
  unlinkSync(socket);
}

const tokenFile = process.env.PUPPET_SERVICE_TOKEN_FILE;
const native = ["direct", "group", "unmentioned", "proactive_direct", "proactive_group",
  "image_direct", "image_group", "receive_voice_direct", "receive_voice_group"];
const capabilities = process.env.HOST_CAPABILITIES?.split(",").map(v => v.trim()).filter(Boolean)
  ?? (tokenFile ? [] : native);
if (!tokenFile && capabilities.some(v => !native.includes(v))) {
  throw new Error("Unsupported Wechat4u capability");
}

function build() {
  // No implicit switch to a remote provider, nor reuse of a previous SDK login.
  if (!tokenFile) return WechatyBuilder.build({puppet:new PuppetWechat4u()});
  const token = readFileSync(tokenFile, "utf8").trim();
  if (!token || !capabilities.length) throw new Error("Missing provider configuration");
  return WechatyBuilder.build({puppet:"wechaty-puppet-service", puppetOptions:{token}});
}

const host = pairingServer({build, directory, secret, capabilities, FileBox});
host.server.listen(socket);
async function shutdown() {
  await host.shutdown();
  process.exit(0);
}
process.once("SIGTERM", shutdown);
process.once("SIGINT", shutdown);
