import { speechToViseme } from '../../packages/engine/sprite-manifest.mjs';

const YAW_DEADBAND = 0.22;
const DROP_SQUASH_DURATION = 0.28;
const STROKE_TIMEOUT = 0.66;
const AUTONOMOUS_POOL = ['idle', 'sit', 'nap', 'walk', 'eat', 'read', 'sulk'];
const TRIGGER_ALIASES = {
  pet: 'pet_head',
  poke: 'poke_body',
  tail: 'tap_tail',
};

function clipDuration(clip, fallback = 0.8) {
  if (!clip) return fallback;
  if (!clip.loop) {
    return clip.frames.length > 1 ? clip.frames.length / clip.fps : Math.max(0.45, 1 / clip.fps);
  }
  return fallback;
}

function touchClipName(type) {
  if (type === 'pet') return 'pet_head';
  if (type === 'tail') return 'tap_tail';
  return 'poke_body';
}

function defaultEmotion(clip) {
  if (clip === 'pet_head' || clip === 'success') return 'joy';
  if (clip === 'poke_body' || clip === 'tap_tail' || clip === 'drag_dangle') return 'surprised';
  if (clip === 'sulk') return 'sorrow';
  return 'neutral';
}

function defaultViseme(clip, speech, time) {
  if (Number.isFinite(speech) && speech >= 0.08) return speechToViseme(speech, time);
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
    const autonomous = behaviorMode === 'autonomous';
    const autoPool = AUTONOMOUS_POOL.filter((id) => Object.hasOwn(clips, id));
    if (!autoPool.includes(defaultClip)) autoPool.unshift(defaultClip);

    const hasClip = (id) => Boolean(id && Object.hasOwn(clips, id));
    const pickClip = (id) => (hasClip(id) ? id : defaultClip);

    let facing = 1;
    let lastTime = 0;
    let lastTouchKey = null;
    let lastTriggerSeq = 0;
    let oneShot = null;
    let strokeStartedAt = null;
    let activeClip = defaultClip;
    let activeClipStart = 0;

    let cycleClip = defaultClip;
    let cycleStart = 0;
    let cycleUntil = 4;

    function resetTransient(time) {
      oneShot = null;
      strokeStartedAt = null;
      cycleClip = defaultClip;
      cycleStart = time;
      cycleUntil = time + (cycleClip === defaultClip ? 4 + random() * 4 : 3 + random() * 4);
      activeClip = defaultClip;
      activeClipStart = time;
    }

    function advanceAutonomous(time) {
      if (!autonomous) return defaultClip;
      if (time < cycleStart) {
        cycleClip = defaultClip;
        cycleStart = time;
        cycleUntil = time + 4 + random() * 4;
      }
      if (time >= cycleUntil) {
        if (autoPool.length > 1) {
          const candidates = autoPool.filter((id) => id !== cycleClip);
          const idx = Math.min(candidates.length - 1, Math.floor(Math.max(0, Math.min(0.999999, random())) * candidates.length));
          cycleClip = candidates[idx];
        } else {
          cycleClip = defaultClip;
        }
        cycleStart = time;
        const spec = clips[cycleClip];
        const minHold = spec && !spec.loop ? clipDuration(spec, 3) : 3;
        cycleUntil = time + minHold + random() * 4;
      }
      return cycleClip;
    }

    function computeSquash(time, touch) {
      if (touch?.gesture !== 'drop' || touch.released == null) return [1, 1];
      const dt = time - touch.released;
      if (dt < 0 || dt >= DROP_SQUASH_DURATION) return [1, 1];
      const u = dt / DROP_SQUASH_DURATION;
      const env = (1 - u) * Math.exp(-u * 1.4) * 0.26;
      const squashY = Math.max(0.65, 1 - Math.sin(u * Math.PI * 2) * env);
      const squashX = 1 / squashY;
      return [squashX, squashY];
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

        const pose = frame?.pose ?? {};
        const yaw = pose.yaw ?? 0;
        if (facing === 1 && yaw < -YAW_DEADBAND) facing = -1;
        else if (facing === -1 && yaw > YAW_DEADBAND) facing = 1;

        const touch = frame?.touch ?? null;
        if (touch && (touch.gesture === 'tap' || !touch.gesture)) {
          const touchKey = `${touch.at}:${touch.type}:${touch.gesture ?? 'react'}`;
          if (touchKey !== lastTouchKey) {
            lastTouchKey = touchKey;
            const candidate = touchClipName(touch.type);
            const clipId = pickClip(candidate);
            oneShot = {
              clip: clipId,
              startedAt: touch.at,
              until: touch.at + clipDuration(clips[clipId], 0.65),
              emotion: null,
              viseme: null,
            };
          }
        }

        const trigger = frame?.behaviorTrigger;
        if (trigger && trigger.seq !== lastTriggerSeq) {
          lastTriggerSeq = trigger.seq;
          const mapped = TRIGGER_ALIASES[trigger.name] ?? trigger.name;
          if (hasClip(mapped)) {
            const duration = Number.isFinite(trigger.opts?.duration) && trigger.opts.duration > 0
              ? trigger.opts.duration
              : clipDuration(clips[mapped], 1.2);
            oneShot = {
              clip: mapped,
              startedAt: trigger.at,
              until: trigger.at + duration,
              emotion: trigger.opts?.emotion ?? null,
              viseme: trigger.opts?.viseme ?? null,
            };
          }
        }

        if (oneShot && time >= oneShot.until) oneShot = null;

        let nextClip = defaultClip;
        let clipStart = 0;
        let oneShotEmotion = null;
        let oneShotViseme = null;
        let isStatic = false;

        const holding = touch?.gesture === 'hold' && time >= touch.at;
        const stroking = touch?.gesture === 'stroke' && touch.type === 'pet'
          && time >= touch.at && (time - (touch.last ?? touch.at)) < STROKE_TIMEOUT;
        const activity = pose.activity ?? 'idle';

        if (holding) {
          nextClip = pickClip('drag_dangle');
          clipStart = touch.at;
          strokeStartedAt = null;
        } else if (oneShot && time >= oneShot.startedAt) {
          nextClip = oneShot.clip;
          clipStart = oneShot.startedAt;
          oneShotEmotion = oneShot.emotion;
          oneShotViseme = oneShot.viseme;
          strokeStartedAt = null;
        } else if (stroking) {
          nextClip = pickClip('pet_head');
          if (strokeStartedAt == null) strokeStartedAt = touch.at;
          clipStart = strokeStartedAt;
        } else {
          strokeStartedAt = null;
          if (activity !== 'idle') {
            nextClip = pickClip(activity);
            clipStart = activeClip === nextClip ? activeClipStart : time;
          } else {
            nextClip = advanceAutonomous(time);
            clipStart = autonomous ? cycleStart : (activeClip === nextClip ? activeClipStart : 0);
            isStatic = nextClip === defaultClip;
          }
        }

        if (nextClip !== activeClip) {
          activeClip = nextClip;
          activeClipStart = clipStart;
        }

        const [squashX, squashY] = computeSquash(time, touch);
        const dropActive = squashX !== 1 || squashY !== 1;
        const clipSpec = clips[nextClip];
        const clipTime = Math.max(0, time - activeClipStart);
        const emotion = frame?.expression?.emotion ?? oneShotEmotion ?? defaultEmotion(nextClip);
        const viseme = frame?.expression?.viseme ?? oneShotViseme ?? defaultViseme(nextClip, pose.speech, time);

        return {
          behavior: {
            clip: nextClip,
            clipTime,
            facing,
            mirror: facing === -1 && Boolean(clipSpec?.mirrorable),
            squashX,
            squashY,
            emotion,
            viseme,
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
