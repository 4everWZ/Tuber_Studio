const VERTEX = `#version 300 es
layout(location = 0) in vec2 position;
layout(location = 1) in vec2 uv;
uniform vec2 viewportScale;
uniform vec2 viewportOffset;
out vec2 uvIn;
void main() {
  gl_Position = vec4(position * viewportScale + viewportOffset, 0., 1.);
  uvIn = uv;
}`;

const FRAGMENT = `#version 300 es
precision mediump float;
uniform sampler2D image;
uniform vec4 textureRegion;
uniform float opacity;
in vec2 uvIn;
out vec4 pixel;
void main() {
  vec2 localUV = (uvIn - textureRegion.xy) / textureRegion.zw;
  if (any(lessThan(localUV, vec2(0.))) || any(greaterThan(localUV, vec2(1.)))) discard;
  pixel = texture(image, localUV) * opacity;
}`;

function compile(gl, type, source) {
  const shader = gl.createShader(type);
  gl.shaderSource(shader, source);
  gl.compileShader(shader);
  if (gl.getShaderParameter(shader, gl.COMPILE_STATUS)) return shader;
  const detail = gl.getShaderInfoLog(shader);
  gl.deleteShader(shader);
  throw new Error(detail);
}

function link(gl) {
  const vert = compile(gl, gl.VERTEX_SHADER, VERTEX);
  const frag = compile(gl, gl.FRAGMENT_SHADER, FRAGMENT);
  const program = gl.createProgram();
  gl.attachShader(program, vert);
  gl.attachShader(program, frag);
  gl.linkProgram(program);
  gl.deleteShader(vert);
  gl.deleteShader(frag);
  if (gl.getProgramParameter(program, gl.LINK_STATUS)) return program;
  const detail = gl.getProgramInfoLog(program);
  gl.deleteProgram(program);
  throw new Error(detail);
}

export function letterbox(bounds, width, height) {
  const [left, top, right, bottom] = bounds;
  const designWidth = right - left;
  const designHeight = bottom - top;
  const scale = Math.min(width / designWidth, height / designHeight);
  return {
    scale,
    x: (width - designWidth * scale) / 2 - left * scale,
    y: (height - designHeight * scale) / 2 - top * scale,
  };
}

export class AvatarRenderer {
  #gl;
  #canvas;
  #createCanvas;
  #program;
  #uniform;
  #position;
  #positionBytes = 0;
  #uv;
  #elements;
  #vao;
  #textures = new Map();
  #topologies = new Map();
  #glMaxTextureSize;
  #maxTextureExtent;
  #hitPixels = new Uint8Array(5 * 5 * 4);

  constructor(canvas, createCanvas, options = {}) {
    const gl = canvas.getContext('webgl2', {
      alpha: true,
      premultipliedAlpha: true,
      stencil: false,
      depth: false,
      antialias: true,
      preserveDrawingBuffer: Boolean(options.preserveDrawingBuffer),
    });
    if (!gl) throw new Error('WebGL 2 is required to render the avatar.');
    this.#gl = gl;
    this.#canvas = canvas;
    this.#createCanvas = createCanvas;
    this.#program = link(gl);
    this.#uniform = Object.fromEntries(
      ['viewportScale', 'viewportOffset', 'textureRegion', 'opacity', 'image'].map((name) => [name, gl.getUniformLocation(this.#program, name)]),
    );
    this.#position = gl.createBuffer();
    this.#uv = gl.createBuffer();
    this.#elements = gl.createBuffer();
    this.#vao = this.#createLayout(this.#uv, this.#elements);
    this.#glMaxTextureSize = gl.getParameter(gl.MAX_TEXTURE_SIZE);
    this.#maxTextureExtent = Math.min(this.#glMaxTextureSize, options.maxTextureExtent ?? 2048);
    gl.enable(gl.BLEND);
    gl.blendFunc(gl.ONE, gl.ONE_MINUS_SRC_ALPHA);
    gl.pixelStorei(gl.UNPACK_PREMULTIPLY_ALPHA_WEBGL, true);
  }

  begin(bounds, width, height) {
    const gl = this.#gl;
    const canvas = this.#canvas;
    if (canvas.width !== width) canvas.width = width;
    if (canvas.height !== height) canvas.height = height;
    const transform = letterbox(bounds, width, height);
    gl.viewport(0, 0, width, height);
    gl.clearColor(0, 0, 0, 0);
    gl.clear(gl.COLOR_BUFFER_BIT);
    gl.useProgram(this.#program);
    gl.activeTexture(gl.TEXTURE0);
    gl.uniform1i(this.#uniform.image, 0);
    gl.uniform2f(this.#uniform.viewportScale, 2 * transform.scale / width, -2 * transform.scale / height);
    gl.uniform2f(this.#uniform.viewportOffset, transform.x * 2 / width - 1, 1 - transform.y * 2 / height);
  }

  #bindTexture(command, frame, pluginId) {
    const gl = this.#gl;
    const { layer, source, sourceKey, textureRevision } = command;
    const image = source ?? frame.images[layer];
    if (!image) throw new Error(`Missing texture source for layer ${layer ?? '(custom)'}`);
    const key = sourceKey == null ? image : `${pluginId}:${sourceKey}`;
    let entry = this.#textures.get(key);
    if (!entry) {
      entry = { native: gl.createTexture() };
      this.#textures.set(key, entry);
    }
    gl.bindTexture(gl.TEXTURE_2D, entry.native);
    if (entry.image === image && entry.revision === textureRevision) return entry.region;

    const region = source ? undefined : frame.rig.textureRegions?.[layer];
    const [x, y, right, bottom] = region ?? [0, 0, image.width, image.height];
    const width = right - x;
    const height = bottom - y;
    const maxExtent = Math.min(this.#glMaxTextureSize, command.maxExtent ?? this.#maxTextureExtent);
    const scale = Math.min(1, maxExtent / Math.max(width, height));
    let input = image;
    if (x || y || width !== image.width || height !== image.height || scale < 1) {
      input = this.#createCanvas(Math.max(1, Math.round(width * scale)), Math.max(1, Math.round(height * scale)));
      const context = input.getContext('2d');
      context.imageSmoothingQuality = 'high';
      context.drawImage(image, x, y, width, height, 0, 0, input.width, input.height);
    }
    if (entry.width === input.width && entry.height === input.height) {
      gl.texSubImage2D(gl.TEXTURE_2D, 0, 0, 0, gl.RGBA, gl.UNSIGNED_BYTE, input);
    } else {
      gl.texImage2D(gl.TEXTURE_2D, 0, gl.RGBA, gl.RGBA, gl.UNSIGNED_BYTE, input);
      entry.width = input.width;
      entry.height = input.height;
    }
    const staticSource = textureRevision == null;
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MIN_FILTER, staticSource ? gl.LINEAR_MIPMAP_LINEAR : gl.LINEAR);
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MAG_FILTER, gl.LINEAR);
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_S, gl.CLAMP_TO_EDGE);
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_T, gl.CLAMP_TO_EDGE);
    if (staticSource) gl.generateMipmap(gl.TEXTURE_2D);
    entry.image = image;
    entry.revision = textureRevision;
    entry.region = [x / image.width, y / image.height, width / image.width, height / image.height];
    return entry.region;
  }

  #createLayout(uv, elements) {
    const gl = this.#gl;
    const vao = gl.createVertexArray();
    gl.bindVertexArray(vao);
    gl.bindBuffer(gl.ARRAY_BUFFER, this.#position);
    gl.vertexAttribPointer(0, 2, gl.FLOAT, false, 0, 0);
    gl.enableVertexAttribArray(0);
    gl.bindBuffer(gl.ARRAY_BUFFER, uv);
    gl.vertexAttribPointer(1, 2, gl.FLOAT, false, 0, 0);
    gl.enableVertexAttribArray(1);
    gl.bindBuffer(gl.ELEMENT_ARRAY_BUFFER, elements);
    return vao;
  }

  #deleteTopology(topology) {
    const gl = this.#gl;
    gl.deleteVertexArray(topology.vao);
    gl.deleteBuffer(topology.uv);
    gl.deleteBuffer(topology.elements);
  }

  #bindTopology(id, pluginId, uvs, indices) {
    const gl = this.#gl;
    if (id == null) {
      gl.bindVertexArray(this.#vao);
      gl.bindBuffer(gl.ARRAY_BUFFER, this.#uv);
      gl.bufferData(gl.ARRAY_BUFFER, uvs, gl.STREAM_DRAW);
      gl.bufferData(gl.ELEMENT_ARRAY_BUFFER, indices, gl.STREAM_DRAW);
      return;
    }
    // An ID identifies a plugin's stable topology for this scene. Deformed
    // positions still stream every draw. Replace the layout if arrays change.
    let pluginTopologies = this.#topologies.get(pluginId);
    if (!pluginTopologies) {
      pluginTopologies = new Map();
      this.#topologies.set(pluginId, pluginTopologies);
    }
    const previous = pluginTopologies.get(id);
    if (previous?.uvs === uvs && previous.indices === indices) {
      gl.bindVertexArray(previous.vao);
      return;
    }
    if (previous) this.#deleteTopology(previous);
    const uv = gl.createBuffer();
    const elements = gl.createBuffer();
    const vao = this.#createLayout(uv, elements);
    gl.bufferData(gl.ARRAY_BUFFER, uvs, gl.STATIC_DRAW);
    gl.bufferData(gl.ELEMENT_ARRAY_BUFFER, indices, gl.STATIC_DRAW);
    pluginTopologies.set(id, { uvs, indices, uv, elements, vao });
  }

  draw(command, frame, pluginId) {
    const gl = this.#gl;
    const { positions, uvs, indices } = command.mesh;
    if (!(positions instanceof Float32Array) || !(uvs instanceof Float32Array) ||
        !(indices instanceof Uint16Array) || positions.length !== uvs.length) {
      throw new TypeError('Mesh buffers must contain Float32 XY/UV and Uint16 indices.');
    }
    const textureRegion = this.#bindTexture(command, frame, pluginId);
    gl.uniform4fv(this.#uniform.textureRegion, command.uvRegion ?? textureRegion);
    gl.uniform1f(this.#uniform.opacity, command.opacity ?? 1);
    this.#bindTopology(command.topologyId, pluginId, uvs, indices);
    gl.bindBuffer(gl.ARRAY_BUFFER, this.#position);
    if (this.#positionBytes < positions.byteLength) {
      this.#positionBytes = positions.byteLength;
      gl.bufferData(gl.ARRAY_BUFFER, this.#positionBytes, gl.STREAM_DRAW);
    }
    gl.bufferSubData(gl.ARRAY_BUFFER, 0, positions);
    gl.drawElements(gl.TRIANGLES, indices.length, gl.UNSIGNED_SHORT, 0);
  }

  hasInk(x, y) {
    if (x < 0 || x >= 1 || y < 0 || y >= 1) return false;
    const gl = this.#gl;
    const width = this.#canvas.width;
    const height = this.#canvas.height;
    const pixelX = Math.floor(x * width);
    const pixelY = height - 1 - Math.floor(y * height);
    const left = Math.max(0, pixelX - 2);
    const bottom = Math.max(0, pixelY - 2);
    const columns = Math.min(width - left, 5);
    const rows = Math.min(height - bottom, 5);
    // Read only after drawing the current pose, including articulated silhouettes.
    gl.readPixels(left, bottom, columns, rows, gl.RGBA, gl.UNSIGNED_BYTE, this.#hitPixels);
    for (let index = 3; index < columns * rows * 4; index += 4) {
      if (this.#hitPixels[index] > 60) return true;
    }
    return false;
  }

  releaseSource(pluginId, sourceKey) {
    if (sourceKey == null) return false;
    const key = typeof sourceKey === 'object' ? sourceKey : `${pluginId}:${sourceKey}`;
    const entry = this.#textures.get(key);
    if (!entry) return false;
    this.#gl.deleteTexture(entry.native);
    this.#textures.delete(key);
    return true;
  }

  clearScene() {
    const gl = this.#gl;
    gl.bindTexture(gl.TEXTURE_2D, null);
    for (const entry of this.#textures.values()) gl.deleteTexture(entry.native);
    this.#textures.clear();
    gl.bindVertexArray(null);
    gl.bindBuffer(gl.ARRAY_BUFFER, null);
    for (const pluginTopologies of this.#topologies.values()) {
      for (const topology of pluginTopologies.values()) this.#deleteTopology(topology);
    }
    this.#topologies.clear();
  }

  dispose() {
    this.clearScene();
    this.#gl.useProgram(null);
    this.#gl.deleteVertexArray(this.#vao);
    for (const buffer of [this.#position, this.#uv, this.#elements]) this.#gl.deleteBuffer(buffer);
    this.#gl.deleteProgram(this.#program);
  }
}
