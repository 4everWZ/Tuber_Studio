async page => {
  const base = await page.evaluate(() => location.origin);
  if (base !== "http://127.0.0.1:18965") {
    throw Error("Use run_private_call.py --visual with the isolated visual fixture");
  }
  const fixtureOrigin = "http://127.0.0.1:18966";

  // Inject synthetic microphone + distinct recognizable camera/screen streams
  await page.addInitScript(() => {
    window.__visualTest = {
      audioTracks: [],
      cameraTracks: [],
      screenTracks: [],
      callContexts: [],
      cameraMode: "red",
      screenMode: "blue",
      denyNextCamera: false,
      drawColor(canvas, color) {
        const ctx = canvas.getContext("2d");
        const fills = {
          red: ["#d92626", "#ffffff"],
          blue: ["#1e4ed8", "#facc15"],
          green: ["#16a34a", "#e879f9"],
          amber: ["#f59e0b", "#111827"],
        };
        const [bg, fg] = fills[color] || ["#444", "#fff"];
        ctx.fillStyle = bg;
        ctx.fillRect(0, 0, canvas.width, canvas.height);
        ctx.fillStyle = fg;
        ctx.fillRect(110, 60, 100, 60);
      },
      makeVideoStream(kind, initialColor, label) {
        const canvas = document.createElement("canvas");
        canvas.width = 320;
        canvas.height = 180;
        window.__visualTest.drawColor(canvas, initialColor);
        const stream = canvas.captureStream(10);
        const [track] = stream.getVideoTracks();
        Object.defineProperty(track, "label", { value: label, configurable: true });
        track.__canvas = canvas;
        track.__setColor = nextColor => window.__visualTest.drawColor(canvas, nextColor);
        if (kind === "camera") window.__visualTest.cameraTracks.push(track);
        else window.__visualTest.screenTracks.push(track);
        return stream;
      },
    };

    const NativeContext = window.AudioContext;
    window.AudioContext = class extends NativeContext {
      constructor(...args) {
        super(...args);
        window.__visualTest.callContexts.push(this);
      }
    };

    navigator.mediaDevices.getUserMedia = async constraints => {
      if (constraints && constraints.video) {
        if (window.__visualTest.denyNextCamera) {
          window.__visualTest.denyNextCamera = false;
          throw Object.assign(new Error("Permission denied"), { name: "NotAllowedError" });
        }
        return window.__visualTest.makeVideoStream(
          "camera",
          window.__visualTest.cameraMode,
          "Synthetic Camera Red"
        );
      }
      const context = new NativeContext();
      const tone = context.createOscillator();
      const gain = context.createGain();
      gain.gain.value = 0.002; // Quiet ambient mic (non-zero PCM, below VAD speaking threshold)
      const dest = context.createMediaStreamDestination();
      tone.connect(gain);
      gain.connect(dest);
      tone.start();
      await context.resume();
      window.__visualTest.micGain = gain;
      window.__visualTest.setMicSpeaking = speaking => {
        gain.gain.value = speaking ? 0.5 : 0.002;
      };
      window.__visualTest.audioTracks.push(...dest.stream.getTracks());
      return dest.stream;
    };

    navigator.mediaDevices.getDisplayMedia = async () => {
      const mode = window.__visualTest.screenMode;
      const label = mode === "blue" ? "Window A Blue" : "Window B Green";
      return window.__visualTest.makeVideoStream("screen", mode, label);
    };
  });

  await page.reload();
  await page.getByRole("button", { name: "私有语音通话" }).waitFor();

  const obs = async () => (await page.request.get(`${fixtureOrigin}/observations`)).json();
  const waitForObs = async (predicate, label, timeoutMs = 12000) => {
    const deadline = Date.now() + timeoutMs;
    let last = null;
    while (Date.now() < deadline) {
      last = await obs();
      if (predicate(last)) return last;
      await page.waitForTimeout(150);
    }
    throw Error(`Timed out waiting for ${label}; last observations=${JSON.stringify(last)}`);
  };

  // 1. Enable incoming calls via policy API, then test Reject, Missed (TTL), and Answer (audio-only!)
  const policyRes = await page.request.put(`${base}/api/v1/agent/private-call/policy`, {
    data: {
      incoming_enabled: true,
      allowed_channels: ["studio"],
      allowed_types: ["companion", "appointment", "reminder", "followup", "urgent"],
      quiet_hours_start: "",
      quiet_hours_end: "",
      quiet_hours_timezone: "Asia/Shanghai",
      allow_urgent_during_quiet_hours: false,
      paused: false,
    },
    failOnStatusCode: true,
  });
  const policyJson = await policyRes.json();

  // Navigate to #settings to prove incoming call banner surfaces across routes
  await page.locator('#workspace-sidebar a[data-page][href="#settings"]').click();
  await page.waitForFunction(() => location.hash === "#settings");

  // 1a. Reject an incoming call
  const req1 = await (await page.request.post(`${base}/api/v1/agent/private-call/incoming`, {
    data: {
      request_id: "browser-incoming-reject",
      reason: "先测试拒接流程",
      call_type: "reminder",
      requested_media: ["audio", "camera"],
    },
    failOnStatusCode: true,
  })).json();
  if (!req1.accepted) throw Error("Expected incoming call 1 to be accepted");
  await page.locator("#incoming-call-banner").waitFor();
  await page.locator("#incoming-call-reject").click();
  await page.locator("#incoming-call-banner").waitFor({ state: "detached" });
  const rejectedRecord = await (await page.request.get(`${base}/api/v1/agent/private-call/calls/${req1.call.call_id}`)).json();
  if (rejectedRecord.state !== "rejected") throw Error("Expected rejected state, got " + rejectedRecord.state);

  // 1b. Answer an incoming call requesting camera+screen -> MUST connect audio-only with camera & screen OFF!
  const req2 = await (await page.request.post(`${base}/api/v1/agent/private-call/incoming`, {
    data: {
      request_id: "browser-incoming-answer",
      reason: "一起检查测试画面",
      call_type: "appointment",
      requested_media: ["audio", "camera", "screen"],
      related_item: { id: "appt-browser-1", summary: "浏览器视觉联调" },
      auth_version: policyJson.auth_version,
    },
    failOnStatusCode: true,
  })).json();
  if (!req2.accepted) throw Error("Expected incoming call 2 to be accepted");
  const activeCallId = req2.call.call_id;
  await page.locator("#incoming-call-banner").waitFor();
  await page.locator("#incoming-call-accept").click();
  await page.getByText(/麦克风已开启/).waitFor();
  await page.locator("#private-call-dialog #chat-pet").waitFor();

  // Verify camera & screen are OFF upon answering (zero <video> elements inside call dialog!)
  if (await page.locator("#private-call-dialog video").count() !== 0) {
    throw Error("Answering an incoming call auto-enabled video!");
  }
  const answeredState = await (await page.request.get(`${base}/api/v1/agent/private-call/calls/${activeCallId}`)).json();
  if (answeredState.active_media.camera.enabled || answeredState.active_media.screen.enabled) {
    throw Error("Backend reported visual source enabled right after answer");
  }

  // 2. Quiet mode first: disable proactive silent visual triggers during camera/screen setup
  await page.locator("#private-call-silent-visual-mode").uncheck();

  // Enable Camera ONLY -> verify RED frame decoded by fixture & backend media state synced
  await page.locator("#private-call-camera-toggle").click();
  await page.locator('#private-call-dialog video[data-visual-source="camera"]').waitFor();
  await waitForObs(
    data => data.received_frames.some(f => f.source === "camera" && f.color === "red"),
    "camera red frame"
  );

  const stateCamOnly = await (await page.request.get(`${base}/api/v1/agent/private-call/calls/${activeCallId}`)).json();
  if (stateCamOnly.active_media.active_visual_source !== "camera") {
    throw Error("Expected active_visual_source=camera, got " + stateCamOnly.active_media.active_visual_source);
  }

  // 3. Enable Screen Share simultaneously -> verify BOTH previews visible & BLUE screen frame decoded
  await page.locator("#private-call-screen-toggle").click();
  await page.locator('#private-call-dialog video[data-visual-source="screen"]').waitFor();
  if (await page.locator("#private-call-dialog video").count() !== 2) {
    throw Error("Expected both camera and screen previews active simultaneously");
  }
  await waitForObs(
    data => data.received_frames.some(
      f => f.source === "screen" && f.color === "blue" && Array.isArray(f.active_sources) && f.active_sources.length === 2
    ),
    "simultaneous screen blue frame"
  );

  const stateBoth = await (await page.request.get(`${base}/api/v1/agent/private-call/calls/${activeCallId}`)).json();
  if (stateBoth.active_media.active_visual_source !== "both") {
    throw Error("Expected active_visual_source=both, got " + stateBoth.active_media.active_visual_source);
  }

  // 4. Switch shared window (Window A Blue -> Window B Green)
  await page.evaluate(() => { window.__visualTest.screenMode = "green"; });
  await page.locator("#private-call-screen-switch").click();
  await page.waitForFunction(() => window.__visualTest.screenTracks[0].readyState === "ended");
  const obsAfterSwitch = await waitForObs(
    data => data.received_frames.some(f => f.source === "screen" && f.color === "green") &&
      data.clear_events.some(e => e.via === "explicit_clear" && e.reason === "screen_switched"),
    "switched screen green frame and clear event"
  );
  if (obsAfterSwitch.visual_triggers.length !== 0) {
    throw Error("Quiet mode unexpectedly fired proactive visual response.create");
  }
  const greenFrame = [...obsAfterSwitch.received_frames].reverse().find(f => f.color === "green");
  const epochBeforeStop = greenFrame.visual_epoch;

  // 5. Silent visual interaction: turn proactive mode ON -> mutate Screen B to AMBER -> triggers response + live subtitle
  await page.locator("#private-call-silent-visual-mode").check();
  await page.evaluate(() => {
    const activeScreenTrack = window.__visualTest.screenTracks.at(-1);
    activeScreenTrack.__setColor("amber");
  });
  const obsAfterProactive = await waitForObs(
    data => data.received_frames.some(f => f.color === "amber") && data.visual_triggers.length === 1,
    "proactive amber visual trigger"
  );
  if (obsAfterProactive.visual_triggers.length !== 1) {
    throw Error("Silent visual change did not trigger response.create");
  }
  await page.locator("#private-call-live-subtitle").waitFor({ timeout: 8000 });
  const subtitleText = await page.locator("#private-call-live-subtitle").textContent();

  // 6. Interrupt active playback via real user voice barge-in -> subtitle clears immediately & cancel sent
  await page.evaluate(() => window.__visualTest.setMicSpeaking(true));
  await page.locator("#private-call-live-subtitle").waitFor({ state: "detached", timeout: 5000 });
  await page.evaluate(() => window.__visualTest.setMicSpeaking(false));
  const obsAfterInterrupt = await waitForObs(
    data => data.interrupts.includes("response.cancel"),
    "voice barge-in response.cancel"
  );
  if (!obsAfterInterrupt.interrupts.includes("response.cancel")) {
    throw Error("Voice barge-in did not send response.cancel");
  }

  // 7. Re-verify quiet mode suppresses proactive trigger on subsequent change
  await page.locator("#private-call-silent-visual-mode").uncheck();
  const triggerCountQuiet = (await obs()).visual_triggers.length;
  await page.evaluate(() => {
    window.__visualTest.screenTracks.at(-1).__setColor("green");
  });
  await page.waitForTimeout(1800);
  if ((await obs()).visual_triggers.length !== triggerCountQuiet) {
    throw Error("Quiet mode unexpectedly fired proactive visual response.create");
  }

  // 8. Browser native "Stop sharing" -> screen track ends, camera + voice + Pet stay alive
  await page.evaluate(() => {
    const track = window.__visualTest.screenTracks.at(-1);
    track.stop();
    track.dispatchEvent(new Event("ended"));
  });
  await page.locator('#private-call-dialog video[data-visual-source="screen"]').waitFor({ state: "detached" });
  if (await page.locator('#private-call-dialog video[data-visual-source="camera"]').count() !== 1) {
    throw Error("Browser stop sharing inadvertently stopped camera");
  }

  // 9. Camera device disconnected -> camera track ends, voice + Pet stay alive
  await page.evaluate(() => {
    const track = window.__visualTest.cameraTracks.at(-1);
    track.stop();
    track.dispatchEvent(new Event("ended"));
  });
  await page.locator('#private-call-dialog video[data-visual-source="camera"]').waitFor({ state: "detached" });
  await page.locator("#private-call-visual-status").filter({ hasText: /画面已停止/ }).waitFor();

  // 10. Camera permission denied -> clear message, call & voice stay alive
  await page.evaluate(() => { window.__visualTest.denyNextCamera = true; });
  await page.locator("#private-call-camera-toggle").click();
  await page.locator("#private-call-visual-status").filter({ hasText: /未获权限/ }).waitFor();
  if (!await page.evaluate(() => window.__visualTest.audioTracks[0].readyState === "live")) {
    throw Error("Camera permission denial broke active microphone stream");
  }

  // 11. Post-stop stale frame protection:
  //     a) Verify server cached frame is cleared (None) and NO new frames arrive after stop
  //     b) Stimulate a late response tagged with the OLD visual_epoch -> MUST be dropped before playback!
  //     c) Stimulate a post-stop user question -> server confirms last_cached_frame === null
  const framesAtStop = (await obs()).received_frames.length;
  await page.waitForTimeout(1600);
  const obsPostStop = await obs();
  if (obsPostStop.received_frames.length !== framesAtStop) {
    throw Error("Stopped visual source kept sending frames");
  }
  if (obsPostStop.last_cached_frame !== null) {
    throw Error("Server cached frame was not cleared after stopping all visual sources");
  }

  const staleStim = await (await page.request.post(`${fixtureOrigin}/stimulus/late_stale_visual`, {
    data: { visual_epoch: epochBeforeStop },
    failOnStatusCode: true,
  })).json();
  await page.waitForTimeout(800);
  const obsAfterStale = await obs();
  if (obsAfterStale.played_by_response[staleStim.response_id]) {
    throw Error("Stale visual response from old visual_epoch was played!");
  }
  if (await page.locator("#private-call-live-subtitle").count() !== 0) {
    throw Error("Stale visual response rendered a subtitle!");
  }

  const postStopQ = await (await page.request.post(`${fixtureOrigin}/stimulus/post_stop_question`, {
    failOnStatusCode: true,
  })).json();
  if (postStopQ.cached_frame !== null) {
    throw Error("Post-stop question saw a stale cached frame");
  }
  await page.locator("#private-call-live-subtitle").filter({ hasText: "现在没有看到共享画面。" }).waitFor({ timeout: 6000 });

  // 12. Hangup -> releases all tracks, closes AudioContext, updates backend state to ended
  await page.getByRole("button", { name: "挂断" }).click();
  await page.waitForFunction(() =>
    window.__visualTest.audioTracks.every(t => t.readyState === "ended") &&
    window.__visualTest.cameraTracks.every(t => t.readyState === "ended") &&
    window.__visualTest.screenTracks.every(t => t.readyState === "ended") &&
    window.__visualTest.callContexts.every(c => c.state === "closed")
  );

  // Wait for best-effort end call sync and reload page to verify persistence
  await page.waitForTimeout(400);
  await page.reload();
  await page.getByRole("button", { name: "私有语音通话" }).waitFor();
  const finalCall = await (await page.request.get(`${base}/api/v1/agent/private-call/calls/${activeCallId}`)).json();
  if (finalCall.state !== "ended" || finalCall.active_media.active_visual_source !== null) {
    throw Error("Unexpected final persisted call state: " + JSON.stringify(finalCall));
  }

  const finalObs = await obs();
  return {
    ok: true,
    call_id: activeCallId,
    rejected_call_id: req1.call.call_id,
    decoded_colors: [...new Set(finalObs.received_frames.map(f => f.color))],
    received_frame_count: finalObs.received_frames.length,
    clear_events_count: finalObs.clear_events.length,
    visual_triggers_count: finalObs.visual_triggers.length,
    interrupts: finalObs.interrupts,
    proactive_subtitle: subtitleText,
    stale_response_dropped: !finalObs.played_by_response[staleStim.response_id],
    post_stop_cached_frame: postStopQ.cached_frame,
    final_call_state: finalCall.state,
  };
}
