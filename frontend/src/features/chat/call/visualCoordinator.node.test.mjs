import assert from "node:assert/strict";
import { test } from "node:test";
import { VisualCoordinator } from "./visualCoordinator.ts";

test("camera and screen work singly, simultaneously, and release cleanly on stop or switch", () => {
  const coordinator = new VisualCoordinator({ changeDiffThreshold: 0.08 });
  const initial = coordinator.snapshot();
  assert.equal(initial.hasLiveVisual, false);
  assert.deepEqual(initial.activeSources, []);

  // Single camera
  const camStart = coordinator.activateSource("camera", "cam-1", "Front Cam");
  assert.equal(camStart.clearEvent, null);
  assert.equal(camStart.visualEpoch, 1);
  assert.deepEqual(coordinator.snapshot().activeSources, ["camera"]);

  // Simultaneous camera + screen
  const scrStart = coordinator.activateSource("screen", "scr-1", "Editor Window");
  assert.equal(scrStart.visualEpoch, 2);
  assert.deepEqual(coordinator.snapshot().activeSources, ["camera", "screen"]);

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

  // Changed screen frame is prioritized first, with full source metadata & active_sources
  const first = coordinator.consumeForAudioAppend({ nowMs: 1050, bufferedAmount: 0 });
  assert.deepEqual(first.payload.video_frames, ["data:image/jpeg;base64,SCR1"]);
  assert.equal(first.payload.video_frame_meta?.[0].source, "screen");
  assert.equal(first.payload.video_frame_meta?.[0].source_id, "scr-1");
  assert.equal(first.payload.video_frame_meta?.[0].captured_at_ms, 1010);
  assert.equal(first.payload.video_frame_meta?.[0].visual_epoch, 2);
  assert.deepEqual(first.payload.video_frame_meta?.[0].active_sources, ["camera", "screen"]);

  // Next audio append gets the queued camera frame
  const second = coordinator.consumeForAudioAppend({ nowMs: 1100, bufferedAmount: 0 });
  assert.deepEqual(second.payload.video_frames, ["data:image/jpeg;base64,CAM1"]);
  assert.equal(second.payload.video_frame_meta?.[0].source, "camera");

  // Switching screen window emits clear event and increments epoch
  const switched = coordinator.activateSource("screen", "scr-2", "Browser Window");
  assert.equal(switched.visualEpoch, 3);
  assert.equal(switched.clearEvent?.type, "input_video_buffer.clear");
  assert.equal(switched.clearEvent?.source, "screen");
  assert.equal(switched.clearEvent?.reason, "screen_switched");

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

  // Stopping screen leaves camera live
  const scrStop = coordinator.stopSource("screen", "browser_stopped");
  assert.equal(scrStop.clearEvent.type, "input_video_buffer.clear");
  assert.deepEqual(coordinator.snapshot().activeSources, ["camera"]);
  assert.equal(coordinator.snapshot().screen.status, "stopped");

  // Stopping camera clears all visual sources and emits video_frames: [] + video_clear: true once
  coordinator.stopSource("camera", "owner_stopped");
  assert.equal(coordinator.snapshot().hasLiveVisual, false);
  const afterStop = coordinator.consumeForAudioAppend({ nowMs: 2000, bufferedAmount: 0 });
  assert.deepEqual(afterStop.payload.video_frames, []);
  assert.equal(afterStop.payload.video_clear, true);
  assert.equal(afterStop.sentFrame, null);

  // Subsequent audio appends after clear send no video fields at all
  const steadyAudio = coordinator.consumeForAudioAppend({ nowMs: 3000, bufferedAmount: 0 });
  assert.deepEqual(steadyAudio.payload, {});
});

test("backlog cap, stale frame expiration, and WebSocket backpressure protect audio", () => {
  const coordinator = new VisualCoordinator({
    maxFrameAgeMs: 1000,
    backpressureBytes: 40000,
  });
  coordinator.activateSource("camera", "cam-1", "Cam");

  // Multiple frames before audio append keep only the latest (bounded backlog = 1)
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

  // Under WebSocket backpressure, drop visual frames instead of stalling audio
  const pressured = coordinator.consumeForAudioAppend({ nowMs: 1300, bufferedAmount: 50000 });
  assert.deepEqual(pressured.payload, {});
  assert.equal(coordinator.snapshot().droppedForBackpressure, 1);

  // Frames older than maxFrameAgeMs are dropped before transmit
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

test("silent visual triggers respect proactive vs quiet mode, barge-in, and reject late stale responses", () => {
  const coordinator = new VisualCoordinator({
    changeDiffThreshold: 0.1,
    silenceWindowMs: 1000,
    proactiveCooldownMs: 5000,
  });
  coordinator.activateSource("screen", "scr-1", "Slide Deck");

  // Quiet mode never triggers unsolicited response.create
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

  // Proactive mode triggers on significant visual change while user is silent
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
  assert.ok(trigger);
  assert.equal(trigger.type, "response.create");
  assert.equal(trigger.response.metadata.trigger, "visual_change");
  assert.equal(trigger.response.metadata.source, "screen");
  assert.equal(trigger.response.metadata.visual_epoch, 1);

  // Server accepts response.created for epoch 1
  assert.deepEqual(
    coordinator.acceptServerEvent({
      type: "response.created",
      response: { id: "resp_v1", metadata: { trigger: "visual_change", visual_epoch: 1 } },
    }),
    { allow: true }
  );

  // User stops screen share while resp_v1 is still in flight -> cancels and marks resp_v1 stale
  const stopped = coordinator.stopSource("screen", "owner_stopped");
  assert.equal(stopped.cancelInFlight, true);
  assert.equal(
    coordinator.acceptServerEvent({
      type: "response.output_audio.delta",
      response_id: "resp_v1",
      metadata: { trigger: "visual_change", visual_epoch: 1 },
    }).allow,
    false
  );

  // Even an unknown late response referencing an old visual_epoch is rejected
  assert.equal(
    coordinator.acceptServerEvent({
      type: "response.output_audio.delta",
      response_id: "resp_late_old_epoch",
      metadata: { trigger: "visual_change", visual_epoch: 1 },
    }).allow,
    false
  );

  // Re-enabling camera and barging in cancels the new in-flight visual response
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
  coordinator.acceptServerEvent({
    type: "response.created",
    response: { id: "resp_v2", metadata: { trigger: "visual_change", visual_epoch: coordinator.getVisualEpoch() } },
  });
  const barge = coordinator.noteUserSpeech(true, 13200);
  assert.equal(barge.bargeIn, true);
  assert.equal(
    coordinator.acceptServerEvent({ type: "response.output_audio.delta", response_id: "resp_v2" }).allow,
    false
  );
});
