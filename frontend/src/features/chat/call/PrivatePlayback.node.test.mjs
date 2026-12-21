import assert from "node:assert/strict";
import { test } from "node:test";
import { PrivatePlayback } from "./PrivatePlayback.ts";

function playbackFixture(confirmed) {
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
  const player = new PrivatePlayback(context, (event) => receipts.push(event), confirmed);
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

function finishSpeech(player, response, status = "completed", transcript = "先听一句。再听一句。") {
  const ids = { response_id: response, item_id: "item_" + response };
  player.event({ type: "response.output_audio_transcript.done", ...ids, transcript });
  player.event({ type: "response.output_audio.done", ...ids });
  player.event({ type: "response.done", ...ids, response: { id: response, status } });
}

test("only a completed response with matching presented PCM is counted, once", () => {
  const spoken = [];
  const { player, present, context } = playbackFixture((entry) => spoken.push(entry));
  enqueue(player, "first", 2, new Int16Array(1600));
  finishSpeech(player, "unrelated");
  finishSpeech(player, "first");
  finishSpeech(player, "first");
  present(1.19);
  player.acknowledge();
  assert.equal(spoken.length, 0);
  context.state = "suspended";
  present(1.2);
  player.acknowledge();
  assert.equal(spoken.length, 0);
  context.state = "running";
  player.acknowledge();
  finishSpeech(player, "first");
  player.acknowledge();
  assert.deepEqual(spoken, [{
    response_id: "first", item_id: "item_first", epoch: 2, content_index: 0,
    transcript: "先听一句。再听一句。", segment: 0, end_ms: 200, played_ms: 200,
  }]);
});

test("muted, cancelled, failed, superseded and unconfirmed responses never count", () => {
  const spoken = [];
  const { player, present } = playbackFixture((entry) => spoken.push(entry));
  for (const [index, status] of ["failed", "cancelled", "muted", "unfinished", "interrupted"].entries()) {
    const pcm = new Int16Array(1600);
    enqueue(player, status, index, pcm);
    if (status === "muted") {
      player.setMuted(true);
      player.setMuted(false);
    } else if (status === "interrupted") {
      player.event({ type: "barge_in", response_id: status });
      finishSpeech(player, status);
    } else if (status !== "unfinished") {
      finishSpeech(player, status, status);
    }
  }
  finishSpeech(player, "unfinished");
  present(3);
  player.acknowledge();
  assert.equal(spoken.length, 0);
});

test("paired Omni clause boundaries preserve just the completed sentence during barge-in", () => {
  const spoken = [];
  const { player, present } = playbackFixture((entry) => spoken.push(entry));
  const ids = { response_id: "r", item_id: "i", content_index: 0 };
  for (const delta of ["已经说完。", "", "还没说完。"]) {
    player.event({ ...ids, type: "response.output_audio.delta", sample_rate_hz: 8000,
      metadata: { model_speak: true, epoch: 1 }, delta: globalThis.btoa("\0".repeat(1600)) });
    player.event({ ...ids, type: "response.output_audio_transcript.delta", delta });
  }
  present(1.25);
  player.event({ type: "barge_in", ...ids });
  assert.deepEqual(spoken.map((x) => [x.transcript, x.end_ms]), [["已经说完。", 200]]);
});

test("a mismatched final transcript cannot extend paired speech with unheard words", () => {
  const spoken = [];
  const { player, present } = playbackFixture((entry) => spoken.push(entry));
  const ids = { response_id: "r", item_id: "item_r", content_index: 0 };
  player.event({ ...ids, type: "response.output_audio.delta", sample_rate_hz: 8000,
    metadata: { model_speak: true, epoch: 1 }, delta: globalThis.btoa("\0".repeat(1600)) });
  player.event({ ...ids, type: "response.output_audio_transcript.delta", delta: "有音频。" });
  finishSpeech(player, "r", "completed", "有音频。缺音频。");
  present(2);
  player.acknowledge();
  assert.deepEqual(spoken, []);
});

test("live subtitles follow output audio clock and clear immediately on barge-in or rejection", () => {
  let presented = 0;
  const subtitles = [];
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
  const player = new PrivatePlayback(context, () => {}, undefined, (text) => subtitles.push(text));
  const ids = { response_id: "sub-1", item_id: "item_sub", content_index: 0 };
  player.event({
    ...ids, type: "response.output_audio.delta", sample_rate_hz: 8000,
    metadata: { model_speak: true, epoch: 1 }, delta: globalThis.btoa("\0".repeat(3200)),
  });
  player.event({ ...ids, type: "response.output_audio_transcript.delta", delta: "看到蓝屏了。" });
  player.event({
    ...ids, type: "response.output_audio.delta", sample_rate_hz: 8000,
    metadata: { model_speak: true, epoch: 1 }, delta: globalThis.btoa("\0".repeat(3200)),
  });
  player.event({ ...ids, type: "response.output_audio_transcript.delta", delta: "切到绿屏啦。" });

  // Before audio starts presenting (t < 1.0), subtitle stays empty
  presented = 0.8;
  player.acknowledge();
  assert.equal(player.activeSubtitle(), "");

  // During first audio span (1.0..1.2), first clause is shown
  presented = 1.05;
  player.acknowledge();
  assert.equal(player.activeSubtitle(), "看到蓝屏了。");

  // During second audio span (1.2..1.4), second clause replaces it
  presented = 1.25;
  player.acknowledge();
  assert.equal(player.activeSubtitle(), "切到绿屏啦。");

  // Barge-in / rejectResponse clears subtitle immediately
  player.rejectResponse("sub-1");
  assert.equal(player.activeSubtitle(), "");
  assert.equal(subtitles.at(-1), "");
});
