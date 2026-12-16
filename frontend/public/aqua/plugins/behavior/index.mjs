import { speechToViseme } from '../../packages/engine/sprite-manifest.mjs';

const YAW_DEADBAND = 0.34;
const DROP_SQUASH_DURATION = 0.28;
const STROKE_TIMEOUT = 0.66;
const AUTONOMOUS_POOL = ['idle', 'sit', 'nap', 'read', 'eat', 'sulk'];
const SUSTAINED_POSTURES = new Set(['sit', 'nap', 'read', 'eat']);
const TRIGGER_ALIASES = { pet: 'pet_head', poke: 'poke_body', tail: 'tap_tail' };
const QUIET_WEIGHTS = [['sit', 0.40], ['read', 0.30], ['nap', 0.20], ['eat', 0.10]];
const LIVELY_WEIGHTS = [['sit', 0.38], ['read', 0.28], ['nap', 0.19], ['eat', 0.10], ['sulk', 0.05]];

function normalizeMode(mode) {
  if (mode === 'lively') return 'lively';
  if (mode === 'quiet' || mode === 'autonomous') return 'quiet';
  return 'reactive';
}

function clipDuration(clip, fallback = 0.8) {
  if (!clip) return fallback;
  if (!clip.loop) return clip.frames.length > 1 ? clip.frames.length / clip.fps : Math.max(0.45, 1 / clip.fps);
  return fallback;
}

function touchClipName(type) {
  return type === 'pet' ? 'pet_head' : type === 'tail' ? 'tap_tail' : 'poke_body';
}

function defaultEmotion(clip) {
  if (clip === 'pet_head' || clip === 'success') return 'joy';
  if (clip === 'poke_body' || clip === 'tap_tail' || clip === 'drag_dangle') return 'surprised';
  return clip === 'sulk' ? 'sorrow' : 'neutral';
}

function defaultViseme(clip, speech, time) {
  if (Number.isFinite(speech) && speech >= 0.08) return speechToViseme(speech, time);
  if (clip === 'speaking') return speechToViseme(0.42 + 0.32 * Math.abs(Math.sin(time * 9.5 + Math.sin(time * 3.1))), time);
  if (clip === 'pet_head' || clip === 'success') return 'smile';
  if (clip === 'sulk') return 'frown';
  if (clip === 'poke_body' || clip === 'tap_tail' || clip === 'drag_dangle') return 'surprised';
  return 'closed';
}

export const behaviorPlugin = {
  id: 'behavior',
  domain: 'rig',
  apiVersion: 1,
  create({ spriteManifest, behaviorMode = 'reactive', random = Math.random } = {}) {
    if (!spriteManifest?.clips) throw new TypeError('behavior plugin requires a valid spriteManifest.');
    const clips = spriteManifest.clips;
    const defaultClip = spriteManifest.defaultClip || 'idle';
    const hasClip = (id) => Boolean(id && Object.hasOwn(clips, id));
    const pickClip = (id) => (hasClip(id) ? id : defaultClip);
    const rand = () => Math.min(0.999999, Math.max(0, random()));

    let mode = normalizeMode(behaviorMode);
    let facing = 1;
    let lastTime = 0;
    let lastTouchKey = null;
    let lastTriggerSeq = 0;
    let oneShot = null;
    let strokeStartedAt = null;
    let activeClip = defaultClip;
    let activeClipStart = 0;
    let transitionQueue = [];
    let postureExpression = null;

    const idleHold = (m, init) => (m === 'lively' ? (init ? 15 + rand() * 15 : 20 + rand() * 30) : (init ? 45 + rand() * 45 : 45 + rand() * 75));
    const postureHold = (m) => (m === 'lively' ? 15 + rand() * 25 : 25 + rand() * 65);
    let cycleClip = defaultClip;
    let cycleStart = 0;
    let cycleUntil = mode === 'reactive' ? Infinity : idleHold(mode, true);

    function pickWeightedPosture() {
      const table = (mode === 'lively' ? LIVELY_WEIGHTS : QUIET_WEIGHTS).filter(([id]) => hasClip(id));
      if (!table.length) {
        const extra = AUTONOMOUS_POOL.filter((id) => id !== defaultClip && hasClip(id));
        return extra.length ? extra[Math.floor(rand() * extra.length)] : defaultClip;
      }
      let roll = rand() * table.reduce((sum, [, w]) => sum + w, 0);
      for (const [id, w] of table) if ((roll -= w) <= 0) return id;
      return table.at(-1)[0];
    }

    function scheduleTransition(fromPosture, toPosture, startTime) {
      const steps = [];
      for (const [ok, name] of [[SUSTAINED_POSTURES.has(fromPosture), `${fromPosture}_out`], [SUSTAINED_POSTURES.has(toPosture), `${toPosture}_in`]]) {
        if (ok && hasClip(name)) steps.push({ clip: name, duration: clipDuration(clips[name], 0.4), startedAt: startTime, until: startTime });
      }
      cycleClip = toPosture;
      if (!steps.length) {
        transitionQueue = [];
        cycleStart = startTime;
        return 0;
      }
      steps[0].until = startTime + steps[0].duration;
      transitionQueue = steps;
      return steps.reduce((acc, s) => acc + s.duration, 0);
    }

    function clearTransitions(toIdle = false, time = 0) {
      transitionQueue = [];
      postureExpression = null;
      if (toIdle) {
        cycleClip = defaultClip;
        cycleStart = time;
        cycleUntil = mode === 'reactive' ? Infinity : time + idleHold(mode, false);
      }
    }

    function resetTransient(time) {
      oneShot = null;
      strokeStartedAt = null;
      clearTransitions(true, time);
      if (mode !== 'reactive') cycleUntil = time + idleHold(mode, true);
      activeClip = defaultClip;
      activeClipStart = time;
    }

    function advanceAutonomous(time) {
      if (time < cycleStart && !transitionQueue.length) resetTransient(time);
      while (transitionQueue.length && time + 1e-9 >= transitionQueue[0].until) {
        const done = transitionQueue.shift();
        if (transitionQueue.length) {
          transitionQueue[0].startedAt = done.until;
          transitionQueue[0].until = done.until + transitionQueue[0].duration;
        } else {
          cycleStart = done.until;
          activeClipStart = done.until;
        }
      }
      if (transitionQueue.length) return transitionQueue[0].clip;
      if (mode === 'reactive' && cycleClip === defaultClip) return defaultClip;
      if (time >= cycleUntil) {
        postureExpression = null;
        if (cycleClip === defaultClip) {
          const next = pickWeightedPosture();
          const transDur = next === defaultClip ? 0 : scheduleTransition(cycleClip, next, time);
          cycleUntil = time + transDur + (next === defaultClip ? idleHold(mode, false) : postureHold(mode));
        } else {
          const transDur = scheduleTransition(cycleClip, defaultClip, time);
          cycleUntil = mode === 'reactive' ? Infinity : time + transDur + idleHold(mode, false);
        }
        if (transitionQueue.length) return transitionQueue[0].clip;
      }
      return cycleClip;
    }

    function computeSquash(time, touch) {
      if (touch?.gesture !== 'drop' || touch.released == null) return [1, 1];
      const dt = time - touch.released;
      if (dt < 0 || dt >= DROP_SQUASH_DURATION) return [1, 1];
      const u = dt / DROP_SQUASH_DURATION;
      const squashY = Math.max(0.65, 1 - Math.sin(u * Math.PI * 2) * (1 - u) * Math.exp(-u * 1.4) * 0.26);
      return [1 / squashY, squashY];
    }

    return {
      seek(frame) {
        const time = frame?.time ?? 0;
        if (time < lastTime) resetTransient(time);
        lastTime = time;
      },
      contributeFrame(frame) {
        const time = frame?.time ?? 0;
        if (time < lastTime) resetTransient(time);
        lastTime = time;

        if (frame?.behaviorMode !== undefined) {
          const nextMode = normalizeMode(frame.behaviorMode);
          if (nextMode !== mode) {
            mode = nextMode;
            if (mode === 'reactive') clearTransitions(true, time);
            else if (cycleClip === defaultClip) cycleUntil = time + idleHold(mode, true);
            else cycleUntil = Math.min(cycleUntil, time + postureHold(mode));
          }
        }

        const pose = frame?.pose ?? {};
        const yaw = pose.yaw ?? 0;
        if (facing === 1 && yaw < -YAW_DEADBAND) facing = -1;
        else if (facing === -1 && yaw > YAW_DEADBAND) facing = 1;

        const touch = frame?.touch ?? null;
        if (touch && (touch.gesture === 'tap' || !touch.gesture)) {
          const touchKey = `${touch.at}:${touch.type}:${touch.gesture ?? 'react'}`;
          if (touchKey !== lastTouchKey) {
            lastTouchKey = touchKey;
            clearTransitions(true, time);
            const clipId = pickClip(touchClipName(touch.type));
            oneShot = { clip: clipId, startedAt: touch.at, until: touch.at + clipDuration(clips[clipId], 0.65), emotion: null, viseme: null };
          }
        }

        const trigger = frame?.behaviorTrigger;
        if (trigger && trigger.seq !== lastTriggerSeq) {
          lastTriggerSeq = trigger.seq;
          const mapped = TRIGGER_ALIASES[trigger.name] ?? trigger.name;
          if (hasClip(mapped)) {
            const isPosture = mapped === defaultClip || SUSTAINED_POSTURES.has(mapped);
            if (isPosture && !trigger.opts?.immediate) {
              oneShot = null;
              const from = transitionQueue.length ? cycleClip : (SUSTAINED_POSTURES.has(activeClip) ? activeClip : cycleClip);
              const transDur = scheduleTransition(from, mapped, time);
              const hold = mapped === defaultClip ? idleHold(mode, false)
                : (Number.isFinite(trigger.opts?.duration) && trigger.opts.duration > 0 ? trigger.opts.duration : postureHold(mode));
              cycleUntil = mode === 'reactive' && mapped === defaultClip ? Infinity : time + transDur + hold;
              postureExpression = (trigger.opts?.emotion || trigger.opts?.viseme)
                ? { emotion: trigger.opts?.emotion ?? null, viseme: trigger.opts?.viseme ?? null } : null;
            } else {
              clearTransitions(true, time);
              const dur = Number.isFinite(trigger.opts?.duration) && trigger.opts.duration > 0 ? trigger.opts.duration : clipDuration(clips[mapped], 1.2);
              oneShot = { clip: mapped, startedAt: trigger.at, until: trigger.at + dur, emotion: trigger.opts?.emotion ?? null, viseme: trigger.opts?.viseme ?? null };
            }
          }
        }

        if (oneShot && time >= oneShot.until) oneShot = null;

        let nextClip = defaultClip;
        let clipStart = 0;
        let shotEmotion = null;
        let shotViseme = null;
        let isStatic = false;
        const holding = touch?.gesture === 'hold' && time >= touch.at;
        const stroking = touch?.gesture === 'stroke' && touch.type === 'pet' && time >= touch.at && (time - (touch.last ?? touch.at)) < STROKE_TIMEOUT;
        const activity = pose.activity ?? 'idle';

        if (holding) {
          clearTransitions(true, time);
          nextClip = pickClip('drag_dangle');
          clipStart = touch.at;
          strokeStartedAt = null;
        } else if (oneShot && time >= oneShot.startedAt) {
          nextClip = oneShot.clip;
          clipStart = oneShot.startedAt;
          shotEmotion = oneShot.emotion;
          shotViseme = oneShot.viseme;
          strokeStartedAt = null;
        } else if (stroking) {
          clearTransitions(true, time);
          nextClip = pickClip('pet_head');
          if (strokeStartedAt == null) strokeStartedAt = touch.at;
          clipStart = strokeStartedAt;
        } else {
          strokeStartedAt = null;
          if (activity !== 'idle') {
            clearTransitions(true, time);
            nextClip = pickClip(activity);
            clipStart = activeClip === nextClip ? activeClipStart : time;
          } else if (mode !== 'reactive' || transitionQueue.length || cycleClip !== defaultClip) {
            nextClip = advanceAutonomous(time);
            clipStart = transitionQueue.length ? transitionQueue[0].startedAt : cycleStart;
            shotEmotion = postureExpression?.emotion ?? null;
            shotViseme = postureExpression?.viseme ?? null;
            isStatic = nextClip === defaultClip;
          } else {
            nextClip = defaultClip;
            isStatic = true;
          }
        }

        if (nextClip !== activeClip) {
          activeClip = nextClip;
          activeClipStart = clipStart;
        }

        const [squashX, squashY] = computeSquash(time, touch);
        const dropActive = squashX !== 1 || squashY !== 1;
        const clipSpec = clips[nextClip];
        return {
          behavior: {
            clip: nextClip,
            clipTime: Math.max(0, time - activeClipStart),
            facing,
            mirror: facing === -1 && Boolean(clipSpec?.mirrorable),
            squashX,
            squashY,
            emotion: frame?.expression?.emotion ?? shotEmotion ?? defaultEmotion(nextClip),
            viseme: frame?.expression?.viseme ?? shotViseme ?? defaultViseme(nextClip, pose.speech, time),
            static: isStatic && !dropActive && (pose.blink ?? 0) === 0,
          },
        };
      },
      buildFrame() {
        return [];
      },
    };
  },
};
