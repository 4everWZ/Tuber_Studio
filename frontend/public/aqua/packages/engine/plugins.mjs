export class PluginRegistry {
  #plugins = new Map();

  constructor(plugins = []) {
    for (const plugin of plugins) this.register(plugin);
  }

  register(plugin) {
    const { id, domain = 'rig', apiVersion = 1, create } = plugin;
    if (!id || domain !== 'rig' || apiVersion !== 1 || typeof create !== 'function') {
      throw new TypeError('A rig plugin needs an ID, the rig domain, API v1 and a create function.');
    }
    if (this.#plugins.has(id)) throw new Error(`Duplicate rig plugin: ${id}`);
    this.#plugins.set(id, plugin);
    return this;
  }

  [Symbol.iterator]() {
    return this.#plugins.values();
  }
}

function errorDetail(error) {
  return error instanceof Error ? error.message : String(error);
}

export class PluginSession {
  #records = [];
  #onHealth;

  constructor(registry, context, onHealth) {
    this.#onHealth = onHealth;
    for (const plugin of registry) {
      const record = { id: plugin.id, state: 'healthy', instance: null };
      this.#records.push(record);
      this.runIsolated(record, 'create', () => {
        const pluginContext = typeof context?.releaseTexture === 'function'
          ? { ...context, releaseTexture: (sourceKey) => context.releaseTexture(plugin.id, sourceKey) }
          : context;
        const instance = plugin.create(pluginContext);
        if (typeof instance?.buildFrame !== 'function') throw new TypeError('Plugin has no buildFrame function.');
        record.instance = instance;
      });
    }
  }

  #publish(record) {
    try {
      this.#onHealth?.({ id: record.id, state: record.state, phase: record.phase, detail: record.detail });
    } catch {
      // A host's health observer can't interrupt a sibling rig plugin.
    }
  }

  runIsolated(record, phase, run, duringDisposal = false) {
    if (record.state === 'degraded' && !duringDisposal) return undefined;
    try {
      return run();
    } catch (error) {
      record.state = 'degraded';
      record.phase = phase;
      record.detail = errorDetail(error);
      this.#publish(record);
      return undefined;
    }
  }

  seek(frame) {
    for (const record of this.#records) {
      this.runIsolated(record, 'seek', () => record.instance?.seek?.(frame));
    }
  }

  render(frame, renderer) {
    for (const record of this.#records) {
      this.runIsolated(record, 'contributeFrame', () => {
        Object.assign(frame, record.instance?.contributeFrame?.(frame));
      });
    }
    const draws = [];
    for (const record of this.#records) {
      this.runIsolated(record, 'buildFrame', () => {
        const commands = record.instance.buildFrame(frame);
        if (!Array.isArray(commands)) throw new TypeError('A frame must contain a list of draw commands.');
        for (const command of commands) {
          if (!command?.mesh || !Number.isFinite(command.order)) {
            throw new TypeError('A draw command needs a mesh and numerical layer order.');
          }
        }
        for (const command of commands) draws.push({ command, record });
      });
    }
    draws.sort((a, b) => a.command.order - b.command.order);
    for (const { command, record } of draws) {
      this.runIsolated(record, 'draw', () => renderer.draw(command, frame, record.id));
    }
  }

  health() {
    return this.#records.map(({ id, state, phase, detail }) => ({ id, state, phase, detail }));
  }

  dispose() {
    for (const record of this.#records) {
      this.runIsolated(record, 'dispose', () => record.instance?.dispose?.(), true);
    }
    this.#records.length = 0;
  }
}
