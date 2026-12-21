import assert from "node:assert/strict";
import { test } from "node:test";
import { VisualCoordinator, buildVisualClearAppend } from "./visualCoordinator.ts";

const FULL_CAPS = { supports_video_frames: true, supports_video_source_switch: true };

test("legacy gateways without both video capabilities block visual sharing while preserving voice", () => {
  for (const caps of [
    undefined,
    {},
    { supports_video_frames: true },
    { supports_video_source_switch: true },
    { supports_video_frames: true, supports_video_source_switch: false },
  ]) {
    const coordinator = new VisualCoordinator();
    coordinator.setServerCapabilities(caps);
    assert.equal(coordinator.isVisualSharingSupported(), false);
    assert.equal(coordinator.beginRequest("camera"), false);
    assert.equal(coordinator.beginRequest("screen"), false);
    assert.equal(
      coordinator.enqueueFrame({
        source: "camera",
        sourceId: "cam-1",
        label: "Cam",
        capturedAtMs: 1000,
        dataUrl: "data:image/jpeg;base64,CAM",
        diffScore: 0.5,
        nowMs: 1000,
      }),
      null
    );
    const consumed = coordinator.consumeForAudioAppend({ nowMs: 1050, bufferedAmount: 0 });
    assert.deepEqual(consumed.payload, {});
    assert.equal(consumed.sentFrame, null);
    assert.equal(coordinator.stopAll("hangup").clearEvent, null);
  }
});

test("camera and screen share a stable combined video_source without mutual cancellation and clear via empty append", () => {
  const coordinator = new VisualCoordinator({ changeDiffThreshold: 0.08 });
  coordinator.setServerCapabilities(FULL_CAPS);
  assert.equal(coordinator.isVisualSharingSupported(), true);

  // Single camera
  const camStart = coordinator.activateSource("camera", "cam-1", "Front Cam");
  assert.equal(camStart.clearEvent, null);
  assert.equal(camStart.visualEpoch, 1);
  assert.equal(camStart.videoSourceKey, "v1:camera=cam-1");

  // Adding screen changes composition once -> emits immediate empty-audio clear & bumps combined video_source
  const scrStart = coordinator.activateSource("screen", "scr-1", "Editor Window");
  assert.equal(scrStart.visualEpoch, 2);
  assert.equal(scrStart.videoSourceKey, "v2:camera=cam-1+screen=scr-1");
  assert.deepEqual(scrStart.clearEvent, buildVisualClearAppend());
  assert.deepEqual(scrStart.clearEvent, {
    type: "input_audio_buffer.append",
    audio: "",
    format: "pcm16",
    sample_rate_hz: 16000,
    video_frames: [],
  });

  // Alternating camera and screen frames carry the EXACT SAME combined video_source string
  coordinator.enqueueFrame({
    source: "camera",
    sourceId: "cam-1",
    label: "Front Cam",
    capturedAtMs: 1000,
    dataUrl: "data:image/jpeg;base64,CAM1",
    diffScore: 0.02,
    nowMs: 1000,
  });
  coordinator.enqueueFrame({
    source: "screen",
    sourceId: "scr-1",
    label: "Editor Window",
    capturedAtMs: 1010,
    dataUrl: "data:image/jpeg;base64,SCR1",
    diffScore: 0.25,
    nowMs: 1010,
  });

  const first = coordinator.consumeForAudioAppend({ nowMs: 1050, bufferedAmount: 0 });
  assert.deepEqual(first.payload, {
    video_frames: ["data:image/jpeg;base64,SCR1"],
    video_source: "v2:camera=cam-1+screen=scr-1",
  });
  assert.equal(first.sentFrame?.source, "screen");

  const second = coordinator.consumeForAudioAppend({ nowMs: 1100, bufferedAmount: 0 });
  assert.deepEqual(second.payload, {
    video_frames: ["data:image/jpeg;base64,CAM1"],
    video_source: "v2:camera=cam-1+screen=scr-1",
  });
  assert.equal(second.sentFrame?.source, "camera");
  assert.equal(first.payload.video_source, second.payload.video_source);

  // Switching screen window changes video_source and sends immediate clear
  const switched = coordinator.activateSource("screen", "scr-2", "Browser Window");
  assert.equal(switched.visualEpoch, 3);
  assert.equal(switched.videoSourceKey, "v3:camera=cam-1+screen=scr-2");
  assert.deepEqual(switched.clearEvent, buildVisualClearAppend());

  // Old screen frame from scr-1 is rejected after switch
  const rejected = coordinator.enqueueFrame({
    source: "screen",
    sourceId: "scr-1",
    label: "Editor Window",
    capturedAtMs: 1200,
    dataUrl: "data:image/jpeg;base64,OLD",
    diffScore: 0.5,
    nowMs: 1200,
  });
  assert.equal(rejected, null);
  assert.equal(coordinator.snapshot().droppedForStale, 1);

  // Stopping screen emits immediate clear and updates video_source back to camera-only
  const scrStop = coordinator.stopSource("screen", "browser_stopped");
  assert.deepEqual(scrStop.clearEvent, buildVisualClearAppend());
  assert.equal(scrStop.videoSourceKey, "v4:camera=cam-1");
  assert.deepEqual(coordinator.snapshot().activeSources, ["camera"]);

  // Stopping camera emits immediate clear and leaves subsequent audio appends without video fields
  const camStop = coordinator.stopSource("camera", "owner_stopped");
  assert.deepEqual(camStop.clearEvent, buildVisualClearAppend());
  assert.equal(camStop.videoSourceKey, "");
  assert.equal(coordinator.snapshot().hasLiveVisual, false);
  const steadyAudio = coordinator.consumeForAudioAppend({ nowMs: 2000, bufferedAmount: 0 });
  assert.deepEqual(steadyAudio.payload, {});
});

test("backlog cap, stale frame expiration, and WebSocket backpressure protect audio", () => {
  const coordinator = new VisualCoordinator({
    maxFrameAgeMs: 1000,
    backpressureBytes: 40000,
  });
  coordinator.setServerCapabilities(FULL_CAPS);
  coordinator.activateSource("camera", "cam-1", "Cam");

  coordinator.enqueueFrame({
    source: "camera",
    sourceId: "cam-1",
    label: "Cam",
    capturedAtMs: 1000,
    dataUrl: "data:image/jpeg;base64,F1",
    diffScore: 0.2,
    nowMs: 1000,
  });
  coordinator.enqueueFrame({
    source: "camera",
    sourceId: "cam-1",
    label: "Cam",
    capturedAtMs: 1200,
    dataUrl: "data:image/jpeg;base64,F2",
    diffScore: 0.3,
    nowMs: 1200,
  });
  assert.equal(coordinator.snapshot().droppedForBacklog, 1);

  const pressured = coordinator.consumeForAudioAppend({ nowMs: 1300, bufferedAmount: 50000 });
  assert.deepEqual(pressured.payload, {});
  assert.equal(coordinator.snapshot().droppedForBackpressure, 1);

  coordinator.enqueueFrame({
    source: "camera",
    sourceId: "cam-1",
    label: "Cam",
    capturedAtMs: 2000,
    dataUrl: "data:image/jpeg;base64,F3",
    diffScore: 0.5,
    nowMs: 2000,
  });
  const expired = coordinator.consumeForAudioAppend({ nowMs: 3500, bufferedAmount: 0 });
  assert.deepEqual(expired.payload, {});
  assert.equal(coordinator.snapshot().droppedForStale, 1);
});

test("plain response.create tracked by response.created id rejects late responses both before and after response.created", () => {
  const coordinator = new VisualCoordinator({
    changeDiffThreshold: 0.1,
    silenceWindowMs: 1000,
    proactiveCooldownMs: 5000,
  });
  coordinator.setServerCapabilities(FULL_CAPS);
  coordinator.activateSource("screen", "scr-1", "Slide Deck");

  // Quiet mode never triggers response.create
  coordinator.setSilentMode("quiet");
  coordinator.enqueueFrame({
    source: "screen",
    sourceId: "scr-1",
    label: "Slide Deck",
    capturedAtMs: 5000,
    dataUrl: "data:image/jpeg;base64,SLIDE1",
    diffScore: 0.4,
    nowMs: 5000,
  });
  const quietConsumed = coordinator.consumeForAudioAppend({ nowMs: 5100, bufferedAmount: 0 });
  assert.equal(
    coordinator.maybeCreateSilentTrigger(quietConsumed.sentFrame, { nowMs: 5100, assistantSpeaking: false }),
    null
  );

  // Proactive mode emits plain response.create without custom metadata
  coordinator.setSilentMode("proactive");
  coordinator.enqueueFrame({
    source: "screen",
    sourceId: "scr-1",
    label: "Slide Deck",
    capturedAtMs: 6000,
    dataUrl: "data:image/jpeg;base64,SLIDE2",
    diffScore: 0.45,
    nowMs: 6000,
  });
  const proactiveConsumed = coordinator.consumeForAudioAppend({ nowMs: 6100, bufferedAmount: 0 });
  const trigger = coordinator.maybeCreateSilentTrigger(proactiveConsumed.sentFrame, {
    nowMs: 6100,
    assistantSpeaking: false,
  });
  assert.deepEqual(trigger, {
    type: "response.create",
    response: { modalities: ["audio", "text"] },
  });

  // Case A: response.created arrives first, then user stops sharing -> late audio delta for that ID is dropped
  assert.deepEqual(
    coordinator.acceptServerEvent({ type: "response.created", response: { id: "resp_v1" } }),
    { allow: true }
  );
  const stopped = coordinator.stopSource("screen", "owner_stopped");
  assert.equal(stopped.cancelInFlight, true);
  assert.deepEqual(stopped.clearEvent, buildVisualClearAppend());
  assert.equal(
    coordinator.acceptServerEvent({ type: "response.output_audio.delta", response_id: "resp_v1" }).allow,
    false
  );
  assert.equal(
    coordinator.acceptServerEvent({ type: "response.done", response_id: "resp_v1", response: { id: "resp_v1", status: "completed" } }).allow,
    false
  );

  // Case B: user stops/barges in BEFORE response.created arrives -> late response.created is caught and cancelled by ID
  coordinator.activateSource("camera", "cam-2", "Desk Cam");
  coordinator.enqueueFrame({
    source: "camera",
    sourceId: "cam-2",
    label: "Desk Cam",
    capturedAtMs: 13000,
    dataUrl: "data:image/jpeg;base64,CAM2",
    diffScore: 0.6,
    nowMs: 13000,
  });
  const camConsumed = coordinator.consumeForAudioAppend({ nowMs: 13100, bufferedAmount: 0 });
  const camTrigger = coordinator.maybeCreateSilentTrigger(camConsumed.sentFrame, {
    nowMs: 13100,
    assistantSpeaking: false,
  });
  assert.ok(camTrigger);

  // Barge-in occurs before response.created arrives
  const barge = coordinator.noteUserSpeech(true, 13200);
  assert.equal(barge.bargeIn, true);
  const lateCreated = coordinator.acceptServerEvent({
    type: "response.created",
    response: { id: "resp_v2_late" },
  });
  assert.deepEqual(lateCreated, {
    allow: false,
    staleResponseId: "resp_v2_late",
    shouldCancel: true,
  });
  assert.equal(
    coordinator.acceptServerEvent({ type: "response.output_audio.delta", response_id: "resp_v2_late" }).allow,
    false
  );

  // Subsequent normal user response plays cleanly
  assert.deepEqual(
    coordinator.acceptServerEvent({ type: "response.created", response: { id: "resp_user_q" } }),
    { allow: true }
  );
  assert.deepEqual(
    coordinator.acceptServerEvent({ type: "response.output_audio.delta", response_id: "resp_user_q" }),
    { allow: true }
  );
});
