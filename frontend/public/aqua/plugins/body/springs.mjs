export function spring(frequency, damping = 1) {
  return { value: 0, speed: 0, frequency, damping };
}

export function advanceSpring(state, target, dt) {
  // The closed-form damped harmonic oscillator stays stable at uneven frame rates.
  const omega = state.frequency;
  const from = state.value - target;
  if (state.damping === 1) {
    const combination = state.speed + omega * from;
    const attenuate = Math.exp(-omega * dt);
    state.value = target + (from + combination * dt) * attenuate;
    state.speed = (state.speed - omega * combination * dt) * attenuate;
    return state.value;
  }
  const decay = state.damping * omega;
  const oscillation = omega * Math.sqrt(1 - state.damping * state.damping);
  const combination = (state.speed + decay * from) / oscillation;
  const phase = oscillation * dt;
  const sine = Math.sin(phase);
  const cosine = Math.cos(phase);
  const attenuate = Math.exp(-decay * dt);
  state.value = target + attenuate * (from * cosine + combination * sine);
  state.speed = attenuate * (
    combination * (oscillation * cosine - decay * sine) -
    from * (oscillation * sine + decay * cosine)
  );
  return state.value;
}

export function articulateMotion() {
  const lean = spring(9.4, 0.96);
  const lift = spring(10.8, 0.85);
  const fabric = spring(6.7, 0.82);
  // The chest catches up with the gaze before the weight shifts and the
  // dress settles. Separate springs keep a reversal continuous at the waist.
  const shoulders = spring(15, 0.95);
  const pelvis = spring(10.5, 0.95);
  const hem = spring(8, 0.8);
  const root = spring(9.1, 0.89);
  const middle = spring(6.3, 0.79);
  const fluke = spring(5.2, 0.68);
  const twist = spring(5.7, 0.83);
  return {
    lean, lift, fabric, shoulders, pelvis, hem, root, middle, fluke, twist,
    update(time, dt, pose, touch) {
      const work = pose.activity === 'working';
      const success = pose.activity === 'success';
      const pet = touch?.type === 'pet';
      const age = touch ? time - touch.at : Infinity;
      const applied = !touch?.gesture && age >= 0 && age < 1.5;
      const shove = applied ? Math.sin(Math.min(1, age / 0.19) * Math.PI / 2) * Math.exp(-age * 3.6) : 0;
      const side = touch?.x < 0.5 ? 1 : -1;
      const sway = Math.sin(time * (work ? 1.97 : 1.11));
      const facing = advanceSpring(shoulders, pose.turn ?? 0, dt);
      const weight = advanceSpring(pelvis, facing, dt);
      advanceSpring(hem, weight, dt);
      const hip = advanceSpring(lean, pose.lean + 0.12 * sway + shove * side * (pet ? 0.28 : 0.85), dt);
      advanceSpring(lift, pose.lift + (success ? 0.14 * (1 + Math.sin(time * 3.1)) : 0) + shove * (pet ? -0.15 : 0.55), dt);
      advanceSpring(fabric, hip + 0.18 * lean.speed, dt);
      const base = advanceSpring(root, pose.tail * 0.86 + 0.49 * hip + sway * (work ? 0.34 : 0.21) + 0.29 * shove, dt);
      const center = advanceSpring(middle, base + 0.15 * root.speed, dt);
      advanceSpring(fluke, center + 0.14 * middle.speed + Math.sin(time * 1.52 - 0.55) * 0.15, dt);
      advanceSpring(twist, pose.tail * 0.26 + hip * 0.27 + Math.sin(time * 1.21 - 1.5) * 0.24, dt);
    },
  };
}
