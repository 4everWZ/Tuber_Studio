import { createCipheriv, createDecipheriv, createHmac, randomBytes } from "node:crypto";
import { DatabaseSync } from "node:sqlite";

// One file per dedicated account. The shared random token never enters SQLite.
export function openJournal(path, token, accountId) {
  const key = createHmac("sha256", token).update("tuber-studio/wechaty/v1").digest();
  const digest = value => createHmac("sha256", key).update(JSON.stringify(value)).digest("hex");
  function seal(value) {
    const iv = randomBytes(12);
    const cipher = createCipheriv("aes-256-gcm", key, iv);
    const data = Buffer.concat([cipher.update(JSON.stringify(value)), cipher.final()]);
    return Buffer.concat([iv, cipher.getAuthTag(), data]);
  }
  function read(raw) {
    const cipher = createDecipheriv("aes-256-gcm", key, raw.subarray(0, 12));
    cipher.setAuthTag(raw.subarray(12, 28));
    return JSON.parse(Buffer.concat([cipher.update(raw.subarray(28)), cipher.final()]).toString());
  }
  const db = new DatabaseSync(path);
  db.exec('PRAGMA synchronous=FULL;' +
    'CREATE TABLE IF NOT EXISTS identity(singleton INTEGER PRIMARY KEY, owner TEXT, session TEXT);' +
    'CREATE TABLE IF NOT EXISTS events(seq INTEGER PRIMARY KEY AUTOINCREMENT, key TEXT UNIQUE, membership TEXT, data BLOB);' +
    'CREATE INDEX IF NOT EXISTS transitions ON events(membership,seq);' +
    'CREATE TABLE IF NOT EXISTS attempts(key TEXT PRIMARY KEY, fingerprint TEXT, data BLOB);');
  const owner = digest(accountId);
  db.prepare("INSERT OR IGNORE INTO identity VALUES(1,?,?)").run(owner, seal(""));
  if (db.prepare("SELECT owner FROM identity").get().owner !== owner) {
    db.close();
    throw new Error("Journal identity or key mismatch");
  }

  const eventKey = ({scope, peer, id}) => digest([scope, peer, id]);
  return {
    close: () => db.close(),
    session: () => read(db.prepare("SELECT session FROM identity").get().session),
    reset(session = "") {
      db.exec("BEGIN IMMEDIATE");
      try {
        db.prepare("UPDATE identity SET session=?").run(seal(session));
        db.exec("DELETE FROM events; COMMIT");
      } catch (error) {
        db.exec("ROLLBACK");
        throw error;
      }
    },
    push(event) {
      const change = event.kind === "message" ? null : digest(event.peer);
      db.prepare("INSERT OR IGNORE INTO events(key,membership,data) VALUES(?,?,?)")
        .run(eventKey(event), change, seal(event));
    },
    departed(peer) {
      const row = db.prepare("SELECT data FROM events WHERE membership=? ORDER BY seq DESC LIMIT 1")
        .get(digest(peer));
      return row && read(row.data).kind === "left";
    },
    batch(cursor) {
      const rows = db.prepare("SELECT seq,data FROM events WHERE seq>? ORDER BY seq LIMIT 50").all(cursor);
      return {cursor: String(rows.at(-1)?.seq ?? cursor), events: rows.map(row => read(row.data))};
    },
    source({scope, peer, reply_to}) {
      const row = db.prepare("SELECT data FROM events WHERE key=?").get(eventKey({scope,peer,id:reply_to}));
      return row && read(row.data);
    },
    attempt(message, reserve) {
      const key = digest(message.id);
      const fields = [message.scope, message.peer, message.text, message.reply_to, message.mention];
      if (message.image) fields.push(message.image.meme_id, message.image.mime, message.image.sha256);
      if (message.voice) fields.push("voice", message.voice.codec, message.voice.duration_ms, message.voice.sha256);
      const fingerprint = digest(fields);
      const row = db.prepare("SELECT fingerprint,data FROM attempts WHERE key=?").get(key);
      if (row) return row.fingerprint === fingerprint ? read(row.data) : {state:"rejected"};
      if (!reserve) return;
      // A crash at any later point must leave a durable, non-retryable entry.
      db.prepare("INSERT INTO attempts VALUES(?,?,?)").run(key, fingerprint, seal({state:"uncertain"}));
    },
    finish(id, result) {
      db.prepare("UPDATE attempts SET data=? WHERE key=?").run(seal(result), digest(id));
      return result;
    },
  };
}
