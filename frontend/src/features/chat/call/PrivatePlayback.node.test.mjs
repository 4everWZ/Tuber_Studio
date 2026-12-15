import assert from "node:assert/strict";
import { test } from "node:test";
import { PrivatePlayback } from "./PrivatePlayback.ts";

function playbackFixture() {
  let presented = 0;
  const context = {
    state: "running",
    currentTime: 1,
    destination: {},
    getOutputTimestamp: () => ({ contextTime: presented }),
    createBuffer(_channels, count, sampleRate) {
      const samples = new Float32Array(count);
      return {
        sampleRate,
        duration: count / sampleRate,
        copyToChannel: (pcm) => samples.set(pcm),
        getChannelData: () => samples,
      };
    },
    createBufferSource: () => ({ connect() {}, disconnect() {}, start() {}, stop() {} }),
  };
  const receipts = [];
  const player = new PrivatePlayback(context, (event) => receipts.push(event));
  return { context, player, receipts, present: (time) => { presented = time; } };
}

function enqueue(player, response, epoch, pcm, sampleRate = 8000) {
  player.event({
    type: "response.audio.delta", response_id: response, item_id: `item_${response}`, epoch,
    sample_rate_hz: sampleRate, delta: globalThis.btoa(String.fromCharCode(...new Uint8Array(pcm.buffer))),
  });
}

test("RMS follows presented PCM and does not advance the playback receipt", () => {
  const { context, player, receipts, present } = playbackFixture();
  const play = (response, epoch) => {
    const pcm = Int16Array.from({ length: 1600 }, (_, index) => index < 400 ? 300 : index < 800 ? 3277 : 8192);
    enqueue(player, response, epoch, pcm);
  };
  play("first", 2);
  assert.equal(player.speechRms(), 0);
  player.acknowledge();
  assert.deepEqual(receipts, []);

  present(1.03);
  assert.ok(player.speechRms() > 0);
  assert.equal(player.speaking(), false);
  present(1.08);
  assert.ok(Math.abs(player.speechRms() - 0.1) < 0.001);
  assert.equal(player.speaking(), true);
  present(1.151);
  assert.ok(Math.abs(player.speechRms() - 0.25) < 0.000001);
  assert.deepEqual(receipts, []);
  player.acknowledge();
  assert.deepEqual(receipts, [{
    type: "playback.ack", response_id: "first", item_id: "item_first", played_ms: 151, committed_ms: 151,
  }]);

  context.state = "suspended";
  assert.equal(player.speechRms(), 0);
  context.state = "running";
  player.event({ type: "barge_in", response_id: "first", epoch: 2 });
  assert.equal(player.speechRms(), 0);
  play("stale", 1);
  assert.equal(player.queue.length, 0);
  play("second", 3);
  player.setMuted(true);
  assert.equal(player.speechRms(), 0);
  assert.equal(player.speaking(), false);
  assert.equal(player.queue.length, 0);
});

test("the played window spans adjacent PCM rates after ACK retires the preceding packet", () => {
  const { player, receipts, present } = playbackFixture();
  enqueue(player, "adjacent", 1, new Int16Array(1000).fill(8192));
  enqueue(player, "adjacent", 1, new Int16Array(2000).fill(16384), 16000);
  const assertRms = (expected) => assert.ok(Math.abs(player.speechRms() - expected) < 0.000001);

  present(1.124);
  assertRms(0.25);
  present(1.125);
  assertRms(0.25);
  assert.deepEqual(receipts, []);
  player.acknowledge();
  assert.equal(player.queue.length, 1);
  assert.deepEqual(receipts, [{
    type: "playback.ack", response_id: "adjacent", item_id: "item_adjacent", played_ms: 125, committed_ms: 125,
  }]);
  assertRms(0.25);
  assert.equal(player.speaking(), true);
  present(1.135);
  assertRms(Math.sqrt((0.25 ** 2 + 0.5 ** 2) / 2));
  assert.equal(receipts.length, 1);
  present(1.26);
  player.acknowledge();
  assert.equal(player.queue.length, 0);
  assertRms(Math.sqrt(0.5 ** 2 / 2));
  player.clear();
  assert.equal(player.speechRms(), 0);
  assert.deepEqual(receipts.map((receipt) => receipt.played_ms), [125, 250]);
});
