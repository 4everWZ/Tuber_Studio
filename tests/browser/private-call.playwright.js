async page => {
  const base = await page.evaluate(() => location.origin);
  if (base !== "http://127.0.0.1:18765") throw Error("Use the isolated Studio and private_call_fixture.py");
  await page.addInitScript(() => {
    if (window.testTracks) return;
    window.testTracks = [];
    window.callContexts = [];
    const NativeContext = window.AudioContext;
    window.AudioContext = class extends NativeContext {
      constructor(...args) { super(...args); window.callContexts.push(this); }
      createBufferSource() {
        const source = super.createBufferSource(), schedule = source.start.bind(source);
        source.start = timestamp => { window.assistantStart = timestamp; schedule(timestamp); };
        return source;
      }
    };
    navigator.mediaDevices.getUserMedia = async () => {
      const context = new NativeContext();
      const tone = context.createOscillator();
      const destination = context.createMediaStreamDestination();
      tone.connect(destination);
      tone.start();
      await context.resume();
      window.testTracks.push(...destination.stream.getTracks());
      if (window.holdPermission) await new Promise(resolve => { window.releasePermission = resolve; });
      return destination.stream;
    };
  });
  // Give the reader a visible synthetic candidate without creating a model turn.
  const candidate = "48a3dca4-782a-4d26-9f65-f282456799df";
  const history = /\/api\/v1\/agent\/chat\?limit=(1|20)$/;
  await page.route(history, async route => {
    const response = await route.fetch();
    const data = await response.json();
    await route.fulfill({response, json:{...data, turns:[{
      request_id: candidate, message:"之前的话题", reply_text:"已收到。", private:true,
    }]}});
  });
  await page.reload();
  const mutations = [];
  const watches = [];
  const tickets = [];
  const playback = [];
  page.on("request", request => {
    if (request.method() === "GET" || !request.url().startsWith(base)) return;
    const route = request.url().slice(base.length);
    if (route === "/api/v1/agent/private-call/memory-watch" || route === "/api/v1/agent/private-call/memory-validate") {
      const stamp = request.postDataJSON().world_stamp;
      if (route.endsWith("/memory-watch")) watches.push(stamp);
      else if (stamp !== watches.at(-1)) mutations.push("inconsistent call guard");
      return;
    }
    if (route === "/api/v1/agent/private-call/playback") {
      playback.push(request.postDataJSON());
      return;
    }
    if (route === "/api/v1/agent/private-call/ticket") tickets.push(request.postDataJSON());
    mutations.push(route);
  });
  const before = await (await page.request.get("http://127.0.0.1:18767/observations")).json();
  const note = {source:"settings", text:"仅在写视频提纲时，每个标题都要以问号结尾。"};
  const preview = await page.request.post(base + "/api/v1/agent/memory/propose", {data:note, failOnStatusCode:true});
  await page.request.post(base + "/api/v1/agent/memory/confirm", {
    data:{...note, stamp:(await preview.json()).stamp}, failOnStatusCode:true});
  const prompts = [];
  page.on("websocket", socket => {
    if (new URL(socket.url()).pathname !== "/v1/realtime") return;
    socket.on("framesent", ({payload}) => {
      const event = JSON.parse(payload);
      if (event.type === "session.update") prompts.push(event.session.instructions);
    });
  });
  await page.getByRole("button", {name:"私有语音通话"}).click();
  if (await page.evaluate(() => window.testTracks.length) || mutations.length || watches.length) throw Error("premature call");
  await page.getByRole("button", {name:"开始通话"}).click();
  await page.getByText(/麦克风已开启/).waitFor();
  if (tickets[0].topic_turn) throw Error("implicitly resumed a chat");
  if (prompts.length !== 1 || prompts[0].includes(note.text)) throw Error("unrelated writing rule entered the call");
  const navigate = async hash => {
    await page.locator(`#workspace-sidebar a[data-page][href="${hash}"]`).click();
    await page.waitForFunction(expected => location.hash === expected, hash);
  };
  await page.locator("#private-call-dialog #chat-pet").evaluate(node => { window.firstPet = node; });
  await page.getByRole("button", {name:"最小化通话"}).click();
  await page.locator("#private-call-dialog").waitFor({state:"hidden"});
  for (const hash of ["#settings", "#characters", "#automation", "#chat"]) {
    await navigate(hash);
    await page.getByRole("button", {name:"恢复通话窗口"}).waitFor();
    await page.waitForFunction(() => document.querySelectorAll("#chat-pet").length === 1 &&
      document.querySelector("#chat-pet") === window.firstPet &&
      window.testTracks.length === 1 && window.testTracks[0].readyState === "live" &&
      window.callContexts.length === 1);
  }
  await page.getByRole("button", {name:"恢复通话窗口"}).click();
  await page.locator("#private-call-dialog #chat-pet").waitFor();
  if (prompts.length !== 1) throw Error("navigation opened a second call");
  const handoff = page.getByRole("button", {name:"将这句话交办"});
  await page.getByText("查看通话转写", {exact:true}).waitFor();
  if (await handoff.count() || await page.locator("#private-call-review").evaluate(panel => panel.open))
    throw Error("transcript opened without owner action");
  await page.getByText("查看通话转写", {exact:true}).click();
  await page.getByLabel("选择要处理的转写").selectOption({label:"整理一份私有提纲"});
  await handoff.waitFor();
  if (watches.length !== 1 || !/^[0-9a-f]{64}$/.test(watches[0])) throw Error("missing call world guard");
  if (await handoff.count() !== 1 || mutations.join() !== "/api/v1/agent/private-call/ticket") throw Error("unconfirmed handoff");
  await page.locator("#private-call-utterances blockquote").filter({hasText:"整理一份私有提纲"}).waitFor();
  const prompted = page.waitForEvent("dialog");
  const remember = page.getByRole("button", {name:"确认并记住原话"});
  const click = remember.click();
  const confirmation = await prompted;
  if (!confirmation.message().includes("整理一份私有提纲")) throw Error("wrong transcript in preview");
  await confirmation.dismiss();
  await click;
  const pet = page.locator("#private-call-dialog #chat-pet");
  await pet.waitFor();
  if (await page.locator("#private-call-dialog video, #private-call-dialog canvas").count())
    throw Error("voice-only call created a portrait or mouth renderer");
  const stimulate = async kind => {
    if (!(await page.request.post("http://127.0.0.1:18767/stimulus/" + kind)).ok()) throw Error("fixture not connected");
  };
  await page.evaluate(() => window.callContexts[0].suspend());
  await stimulate("speech");
  await page.waitForFunction(() => Number.isFinite(window.assistantStart));
  await page.waitForTimeout(600);
  if ((await (await page.request.get("http://127.0.0.1:18767/observations")).json()).played !== before.played)
    throw Error("queued PCM was acknowledged before playback");
  if (playback.length) throw Error("suspended speech entered private history");
  await page.evaluate(() => window.callContexts[0].resume());
  const heard = async id => {
    for (let i = 0; i < 60; i++) {
      const response = await page.request.get("http://127.0.0.1:18767/observations");
      if ((await response.json()).played_by_response[id] > 0) return;
      await page.waitForTimeout(100);
    }
    throw Error("no audible samples acknowledged for " + id);
  };
  await heard("voice-1");
  const spoken = page.locator("#private-call-spoken");
  await spoken.locator("summary").filter({hasText:"本次已播完 2 句"}).click();
  await spoken.getByText("第二句也结束了。").waitFor();
  if (await spoken.locator("li").count() !== 2) throw Error("private speech not counted per sentence");
  const changeDisplay = async data => {
    const reply = await page.request.put(base + "/api/v1/system/settings/performance", {data});
    if (!reply.ok()) throw Error("display update failed");
  };
  await changeDisplay({pets_enabled:false, avatar_enabled:true});
  await pet.waitFor({state:"hidden"});
  if (!await page.evaluate(() => window.testTracks[0].readyState === "live")) throw Error("display change stopped microphone");
  await stimulate("speech");
  await heard("voice-2");
  await stimulate("interrupt");
  await stimulate("speech");
  await heard("voice-3");
  const mute = page.locator("#private-call-mute");
  await mute.click();
  await stimulate("speech");
  await page.waitForTimeout(500);
  await mute.click();
  const posted = page.waitForResponse(response => response.url() === base + "/api/v1/agent/tasks" && response.request().method() === "POST");
  await handoff.click();
  const task = await (await posted).json();
  if (!task.id || task.goal !== "整理一份私有提纲") throw Error("incorrect handoff");
  await page.getByRole("button", {name:"挂断"}).click();
  await changeDisplay({pets_enabled:true});
  await page.locator(".chat-pet-float #chat-pet").waitFor();
  await page.waitForFunction(() => window.testTracks.length === 1 && window.testTracks[0].readyState === "ended" &&
    window.callContexts.length === 1 && window.callContexts[0].state === "closed");
  const after = await (await page.request.get("http://127.0.0.1:18767/observations")).json();
  if (playback.length !== 1 || playback[0].response_id !== "voice-1" || playback[0].played_ms < 3000 ||
      await spoken.count()) throw Error("wrong private playback or transcript retained after hangup");
  if (after.input <= before.input || !after.played || after.closed !== before.closed + 1) throw Error(JSON.stringify(after));
  if ((after.played_by_response["voice-2"] || 0) >= 3000 || (after.played_by_response["voice-3"] || 0) >= 3000 ||
      after.played_by_response["voice-4"]) throw Error("interrupted or muted audio was counted as played");
  const expected = ["/api/v1/agent/private-call/ticket", "/api/v1/agent/memory/propose", "/api/v1/agent/tasks"];
  if (mutations.join() !== expected.join()) throw Error("Unexpected business writes: " + mutations);
  const retained = await (await page.request.get(base + "/api/v1/agent/tasks/" + task.id)).json();
  if (retained.id !== task.id || retained.status === "cancelled") throw Error("hangup lost the task");
  await page.evaluate(() => { window.holdPermission = true; });
  await page.getByRole("button", {name:"私有语音通话"}).click();
  await page.locator("#private-call-options summary").click();
  const continuation = page.getByLabel("接着聊刚才的私聊话题");
  await continuation.check();
  await page.locator("#private-call-topic").fill("单独指定");
  if (await continuation.isChecked() || await continuation.isEnabled()) throw Error("manual topic mixed with history");
  await page.locator("#private-call-topic").fill("");
  await continuation.check();
  await page.getByRole("button", {name:"开始通话"}).click();
  await page.waitForFunction(() => typeof window.releasePermission === "function");
  if (tickets[1].topic_turn !== candidate) throw Error("missing explicit continuation");
  await page.unroute(history);
  await pet.waitFor();
  await page.getByRole("button", {name:"挂断"}).click();
  await page.evaluate(() => window.releasePermission());
  await page.waitForFunction(() => window.testTracks.every(track => track.readyState === "ended") &&
    window.callContexts.every(context => context.state === "closed"));
  if (mutations.join() !== [...expected, "/api/v1/agent/private-call/ticket"].join())
    throw Error("Late microphone permission triggered a business action");

  let owner = "fixture-owner-one";
  let form = "q";
  let outfit = "default_q_maid";
  let selection = null;
  let moduleAvailable = true;
  let rejectSettings = false;
  let characterId = "whale";
  const mockModule = `
    export async function mountDafeiyu(canvas, {form, resolveAsset, autoplay, pointer}) {
      if (!autoplay || !pointer) throw Error("Unexpected mount options");
      async function drawForm(nextForm) {
        if (!["q", "mature"].includes(nextForm)) throw Error("Unexpected form");
        const source = resolveAsset(nextForm, "01.png");
        if (!source.startsWith("blob:")) throw Error("Imported asset escaped the browser");
        const image = new Image();
        image.src = source;
        await image.decode();
        const ctx = canvas.getContext("2d");
        ctx.drawImage(image, 0, 0, canvas.width, canvas.height);
        canvas.dataset.mockPetForm = nextForm;
      }
      await drawForm(form);
      canvas.dataset.mockPet = "mounted";
      window.mockPetMounts = (window.mockPetMounts || 0) + 1;
      return {
        async setForm(nextForm) {
          await drawForm(nextForm);
          window.mockPetFormChanges = (window.mockPetFormChanges || 0) + 1;
        },
        setPose({speech}) { window.mockPetSpeech = Math.max(window.mockPetSpeech || 0, speech); },
        setActivity(activity) { canvas.dataset.activity = activity; },
        dispose() { window.mockPetDisposals = (window.mockPetDisposals || 0) + 1; }
      };
    }
  `;
  await page.route("**/aqua/characters/dafeiyu/index.mjs", route =>
    moduleAvailable
      ? route.fulfill({contentType:"text/javascript", body:mockModule})
      : route.fulfill({status:404, body:"fixture module unavailable"}));
  await page.route("**/api/v1/agent/chat?limit=*", async route => {
    const response = await route.fetch();
    const history = await response.json();
    await route.fulfill({response, json:{...history, character_id:characterId, account_id:owner,
      pet:{character_id:characterId, revision:selection?.revision ?? 0, selected:selection?.asset ?? null}}});
  });
  await page.route("**/api/v1/system/status", async route => {
    const response = await route.fetch();
    const status = await response.json();
    await route.fulfill({response, json:{...status, character:{...status.character, id:characterId}}});
  });
  await page.route("**/api/v1/system/settings/performance", route =>
    rejectSettings
      ? route.fulfill({status:401, json:{code:"UNAUTHORIZED", message:"fixture session ended"}})
      : route.continue());
  await page.route("**/api/v1/persona/embodiment/whale", route =>
    route.fulfill({json:{character_id:"whale", active_form:form, active_outfit_id:outfit, outfits:[]}}));

  const refreshChat = () => page.evaluate(() => document.dispatchEvent(new Event("operator-chat-changed")));
  const refreshWardrobe = () => page.evaluate(() =>
    window.dispatchEvent(new CustomEvent("tuber:control-sync", {detail:{domain:"persona", refresh:true}})));
  const refreshCharacter = () => page.evaluate(() => document.dispatchEvent(new Event("studio-character-change")));
  const packButton = page.getByRole("button", {name:/^角色包/});
  const packDialog = page.getByRole("dialog", {name:"本机角色包"});
  const canvas = page.locator("canvas[data-mock-pet=mounted]");
  await refreshChat();
  await packButton.click();
  const packInput = packDialog.getByLabel("选择角色包目录");
  await page.waitForFunction(() => !document.querySelector("#local-pet-package-title")
    ?.parentElement.querySelector("input[type=file]")?.disabled);
  await packInput.evaluate(async input => {
    const files = new DataTransfer();
    for (const [form, width, height] of [["q",1752,2336], ["mature",1664,2496]]) {
      const canvas = document.createElement("canvas");
      canvas.width = width;
      canvas.height = height;
      const context = canvas.getContext("2d");
      context.fillStyle = form === "q" ? "#66c5c9" : "#956ccd";
      context.fillRect(width / 4, height / 4, width / 2, height / 2);
      const png = await new Promise(resolve => canvas.toBlob(resolve, "image/png"));
      for (let frame = 1; frame <= 6; frame++) {
        const name = `0${frame}.png`;
        const file = new File([png], name, {type:"image/png"});
        files.items.add(file);
      }
    }
    // Preserve directory metadata even on Chromium versions that clone File wrappers.
    Object.defineProperty(input, "files", {value:Array.from(files.files).map((file, index) => {
      const form = index < 6 ? "q" : "mature";
      Object.defineProperty(file, "webkitRelativePath", {configurable:true, value:`fixture/${form}/png/${file.name}`});
      return file;
    })});
    input.dispatchEvent(new Event("change", {bubbles:true}));
    delete input.files;
  });
  await packDialog.getByAltText("Q 版素材预览").waitFor();
  await packDialog.getByAltText("成女版素材预览").waitFor();
  await packDialog.getByRole("button", {name:"关闭", exact:true}).click();
  await canvas.waitFor();
  const stableCanvas = await canvas.elementHandle();
  await navigate("#settings");
  if (!await stableCanvas.evaluate(node => node === document.querySelector("canvas[data-mock-pet]")))
    throw Error("navigation replaced the dynamic Pet canvas");
  await navigate("#chat");
  await page.getByRole("button", {name:"私有语音通话"}).click();
  await page.locator("#private-call-temporary").check();
  await page.evaluate(() => { window.holdPermission = false; });
  await page.getByRole("button", {name:"开始通话"}).click();
  await page.getByText(/麦克风已开启/).waitFor();
  await stimulate("speech");
  await page.waitForFunction(() => window.mockPetSpeech > 0);
  await page.getByRole("button", {name:"最小化通话"}).click();
  await navigate("#settings");
  characterId = "fixture-unadapted";
  await refreshCharacter();
  await page.waitForFunction(() => window.testTracks.at(-1).readyState === "ended" &&
    window.callContexts.at(-1).state === "closed");
  await canvas.waitFor({state:"detached"});
  await page.locator("#chat-pet").waitFor();
  if (await packButton.count()) throw Error("an unadapted character exposed the package");
  characterId = "whale";
  await refreshCharacter();
  await canvas.waitFor();
  const formCanvas = await canvas.elementHandle();
  const mountsBeforeFormChange = await page.evaluate(() => window.mockPetMounts);
  form = "mature";
  outfit = "default_mature_outfit";
  await refreshWardrobe();
  await page.locator('canvas[data-mock-pet-form="mature"]').waitFor();
  if (!await formCanvas.evaluate(node => node === document.querySelector('canvas[data-mock-pet-form="mature"]')) ||
      !await page.evaluate(mounts => window.mockPetMounts === mounts && window.mockPetFormChanges === 1,
        mountsBeforeFormChange)) throw Error("a compatible wardrobe form switch replaced the runtime");
  await page.getByText("当前衣装暂无动态皮肤，展示常规版基础女仆装", {exact:true}).waitFor();
  await page.getByRole("button", {name:"关闭基础皮肤提示"}).click();
  await page.getByText("当前衣装暂无动态皮肤，展示常规版基础女仆装", {exact:true}).waitFor({state:"detached"});
  await page.locator('canvas[data-mock-pet-form="mature"]').waitFor();
  outfit = "fixture-custom-mature";
  await refreshWardrobe();
  await canvas.waitFor({state:"detached"});
  await packButton.click();
  await packDialog.getByText(/衣橱造型不匹配/).waitFor();
  await packDialog.getByRole("button", {name:"关闭", exact:true}).click();
  form = "q";
  outfit = "default_q_maid";
  await refreshWardrobe();
  await canvas.waitFor();
  await page.emulateMedia({reducedMotion:"reduce"});
  await canvas.waitFor({state:"detached"});
  await page.emulateMedia({reducedMotion:"no-preference"});
  await canvas.waitFor();
  selection = {revision:1, asset:{asset_id:"invalid", preview_url:"/fixture-unlicensed.png",
    source:{author:"Fixture", url:"http://example.invalid"}, license:{name:"Test", url:"https://example.invalid"}}};
  await page.evaluate(() => document.dispatchEvent(new Event("operator-chat-changed")));
  await canvas.waitFor({state:"detached"});
  if ((await page.locator("#chat-agent-avatar").getAttribute("src"))?.includes("fixture-unlicensed"))
    throw Error("ineligible expression replaced the fallback");
  selection = {revision:2, asset:null};
  await refreshChat();
  await canvas.waitFor();

  owner = "fixture-owner-two";
  await refreshChat();
  await canvas.waitFor({state:"detached"});
  await packButton.click();
  if (await packDialog.getByAltText("Q 版素材预览").count()) throw Error("another owner saw the local pack");
  await packDialog.getByRole("button", {name:"关闭", exact:true}).click();
  owner = "fixture-owner-one";
  await refreshChat();
  await canvas.waitFor();

  moduleAvailable = false;
  await page.reload();
  await packButton.click();
  await packDialog.getByText(/动态引擎加载失败/).waitFor();
  await packDialog.getByAltText("Q 版素材预览").waitFor();
  page.once("dialog", confirmation => confirmation.accept());
  await packDialog.getByRole("button", {name:"移除角色包"}).click();
  await packDialog.getByAltText("Q 版素材预览").waitFor({state:"detached"});
  await packDialog.getByRole("button", {name:"关闭", exact:true}).click();
  await page.getByRole("button", {name:"私有语音通话"}).click();
  await page.getByRole("button", {name:"开始通话"}).click();
  await page.getByText(/麦克风已开启/).waitFor();
  await page.getByRole("button", {name:"最小化通话"}).click();
  rejectSettings = true;
  await refreshWardrobe();
  await page.locator("#login-form").waitFor();
  await page.waitForFunction(() => window.testTracks.every(track => track.readyState === "ended") &&
    window.callContexts.every(context => context.state === "closed"));
  if (await page.locator("#chat-pet, #private-call-dialog").count()) throw Error("401 retained the companion");
  return after;
}
