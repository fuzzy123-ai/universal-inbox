const vertexLimit = 120_000;
const lineLimit = 55_000;

function finite(values) {
  if (!values.every(value => Number.isFinite(value) && Math.abs(value) <= 1e18)) throw new Error("geometry");
  return values;
}

function geometry() {
  const points = [];
  const edges = [];
  return {
    points, edges,
    vertex(point) {
      if (points.length >= vertexLimit) throw new Error("geometry_limit");
      points.push(finite(point));
      return points.length - 1;
    },
    edge(a, b) {
      if (!Number.isInteger(a) || !Number.isInteger(b) || a < 0 || b < 0 || a >= points.length || b >= points.length) {
        throw new Error("geometry");
      }
      if (edges.length >= lineLimit) throw new Error("geometry_limit");
      edges.push([a, b]);
    },
    path(indices, close = false) {
      for (let index = 1; index < indices.length; index++) this.edge(indices[index - 1], indices[index]);
      if (close && indices.length > 2) this.edge(indices.at(-1), indices[0]);
    },
  };
}

function* linesOf(text) {
  let start = 0;
  let lineCount = 0;
  while (start < text.length) {
    const next = text.indexOf("\n", start);
    const end = next === -1 ? text.length : next;
    if (end - start > 8192 || ++lineCount > 600_000) throw new Error("geometry_limit");
    yield text.slice(start, end).trimEnd();
    start = end + 1;
  }
}

function obj(data, result) {
  for (const raw of linesOf(new TextDecoder().decode(data))) {
    const [key, ...args] = raw.split("#", 1)[0].trim().split(/\s+/);
    if (key === "v" && args.length >= 3) result.vertex(args.slice(0, 3).map(Number));
    if (key !== "f" && key !== "l") continue;
    const indices = args.map(value => {
      const text = value.split("/", 1)[0];
      if (!/^-?[1-9]\d*$/.test(text)) throw new Error("geometry");
      const n = Number(text);
      return n > 0 ? n - 1 : result.points.length + n;
    });
    result.path(indices, key === "f");
  }
}

function stl(data, result) {
  const bytes = new DataView(data);
  const count = data.byteLength >= 84 ? bytes.getUint32(80, true) : -1;
  if (count >= 0 && data.byteLength === 84 + 50 * count) {
    if (count * 3 > lineLimit) throw new Error("geometry_limit");
    for (let index = 0; index < count; index++) {
      const start = 96 + 50 * index;
      const triangle = [0, 12, 24].map(offset => result.vertex(
        [0, 4, 8].map(axis => bytes.getFloat32(start + offset + axis, true)),
      ));
      result.path(triangle, true);
    }
    return;
  }
  const text = new TextDecoder().decode(data);
  if (!/^\s*solid\b/i.test(text)) throw new Error("geometry");
  let triangle = [];
  for (const line of linesOf(text)) {
    const match = /^\s*vertex\s+(\S+)\s+(\S+)\s+(\S+)\s*$/i.exec(line);
    if (!match) continue;
    triangle.push(result.vertex(match.slice(1).map(Number)));
    if (triangle.length === 3) {
      result.path(triangle, true);
      triangle = [];
    }
  }
  if (triangle.length) throw new Error("geometry");
}

function dxf(data, result) {
  const lines = linesOf(new TextDecoder().decode(data));
  let inEntities = false;
  let key = "";
  let fields = [];
  const points = (x, y) => result.vertex([x, y, 0]);
  function draw() {
    if (!inEntities) return;
    const get = (code, fallback) => fields.find(([tag]) => tag === code)?.[1] ?? fallback;
    if (key === "LINE") {
      result.edge(points(get(10), get(20)), points(get(11), get(21)));
    } else if (key === "LWPOLYLINE") {
      const xs = fields.filter(([tag]) => tag === 10);
      const ys = fields.filter(([tag]) => tag === 20);
      if (xs.length !== ys.length) throw new Error("geometry");
      result.path(xs.map(([, x], i) => points(x, ys[i][1])), (get(70, 0) & 1) === 1);
    } else if (key === "CIRCLE" || key === "ARC") {
      const x = get(10), y = get(20), radius = get(40);
      const start = key === "ARC" ? get(50) : 0;
      let end = key === "ARC" ? get(51) : 360;
      if (end < start) end += 360;
      if (!(radius > 0 && end >= start && end - start <= 360)) throw new Error("geometry");
      result.path(Array.from({length: 49}, (_, index) => {
        const rad = (start + (end - start) * index / 48) * Math.PI / 180;
        return points(x + Math.cos(rad) * radius, y + Math.sin(rad) * radius);
      }));
    }
  }
  for (const code of lines) {
    const next = lines.next();
    if (next.done) break;
    const tag = Number(code.trim());
    const val = next.value.trim();
    if (tag === 0) {
      draw();
      key = val;
      fields = [];
      if (key === "ENDSEC") inEntities = false;
    } else if (key === "SECTION" && tag === 2) {
      inEntities = val === "ENTITIES";
    } else if (inEntities && [10, 20, 11, 21, 40, 50, 51, 70].includes(tag)) {
      if (fields.length >= 24_000) throw new Error("geometry_limit");
      fields.push([tag, val ? Number(val) : NaN]);
    }
  }
  draw();
}

function gltf(data, binary, result) {
  const decoder = new TextDecoder("utf-8", {fatal: true});
  let document;
  let payload;
  if (binary) {
    const input = new DataView(data);
    if (data.byteLength < 20 || input.getUint32(0, true) !== 0x46546c67 ||
        input.getUint32(4, true) !== 2 || input.getUint32(8, true) !== data.byteLength) throw new Error("geometry");
    const jsonSize = input.getUint32(12, true);
    const next = jsonSize + 20;
    if (next + 8 > data.byteLength || input.getUint32(16, true) !== 0x4e4f534a ||
        input.getUint32(next + 4, true) !== 0x004e4942 ||
        next + 8 + input.getUint32(next, true) !== data.byteLength) throw new Error("geometry");
    document = JSON.parse(decoder.decode(new Uint8Array(data, 20, jsonSize)));
    payload = new DataView(data, next + 8);
  } else {
    document = JSON.parse(decoder.decode(data));
  }
  if (document.asset?.version !== "2.0" || document.extensionsRequired?.length ||
      !Array.isArray(document.buffers) || !Array.isArray(document.meshes)) throw new Error("geometry");
  if (document.buffers.length > 16 || document.meshes.length > 4096 ||
      document.bufferViews?.length > 16_384 || document.accessors?.length > 16_384) throw new Error("geometry_limit");
  const buffers = document.buffers.map(({uri, byteLength}, index) => {
    let value;
    if (binary && index === 0 && uri === undefined) {
      value = payload;
    } else if (typeof uri === "string" && /^data:application\/(?:octet-stream|gltf-buffer);base64,[A-Za-z0-9+/]+=*$/.test(uri)) {
      const raw = atob(uri.slice(uri.indexOf(",") + 1));
      value = new DataView(Uint8Array.from(raw, char => char.charCodeAt(0)).buffer);
    } else {
      throw new Error("geometry_external");
    }
    if (!Number.isSafeInteger(byteLength) || byteLength < 0 || value.byteLength < byteLength) throw new Error("geometry");
    return new DataView(value.buffer, value.byteOffset, byteLength);
  });
  function accessor(id, positions) {
    const a = document.accessors?.[id];
    const bv = document.bufferViews?.[a?.bufferView];
    const buf = buffers[bv?.buffer];
    const sizes = {5121: 1, 5123: 2, 5125: 4, 5126: 4};
    const size = sizes[a?.componentType];
    if (!buf || !size || !a || a.sparse || a.normalized ||
        (positions ? (a.type !== "VEC3" || a.componentType !== 5126) : (a.type !== "SCALAR" || a.componentType === 5126))) {
      throw new Error("geometry");
    }
    const width = size * (positions ? 3 : 1);
    const begin = bv.byteOffset ?? 0;
    const offset = a.byteOffset ?? 0;
    const stride = bv.byteStride ?? width;
    if (![a.count, begin, offset, stride, bv.byteLength].every(Number.isSafeInteger) ||
        a.count <= 0 || a.count > vertexLimit || begin < 0 || offset < 0 || stride < width ||
        offset + stride * (a.count - 1) + width > bv.byteLength || begin + bv.byteLength > buf.byteLength) throw new Error("geometry");
    return {a, buf, start: begin + offset, stride, size};
  }
  function transform(value, chain) {
    for (const n of chain) {
      if (n.matrix !== undefined) {
        if (n.matrix.length !== 16) throw new Error("geometry");
        const m = finite(n.matrix);
        value = [0, 1, 2].map(i => m[i] * value[0] + m[i + 4] * value[1] + m[i + 8] * value[2] + m[i + 12]);
      } else {
        const scale = n.scale === undefined ? [1, 1, 1] : finite(n.scale);
        const t = n.translation === undefined ? [0, 0, 0] : finite(n.translation);
        const [x, y, z, w] = n.rotation === undefined ? [0, 0, 0, 1] : finite(n.rotation);
        const [vx, vy, vz] = value.map((v, i) => v * scale[i]);
        const [a, b, c] = [2 * (y * vz - z * vy), 2 * (z * vx - x * vz), 2 * (x * vy - y * vx)];
        value = [vx + w * a + y * c - z * b + t[0], vy + w * b + z * a - x * c + t[1], vz + w * c + x * b - y * a + t[2]];
      }
    }
    return value;
  }
  function mesh(meshId, chain) {
    for (const primitive of document.meshes[meshId]?.primitives ?? []) {
      if (![undefined, 1, 4].includes(primitive.mode)) continue;
      const position = accessor(primitive.attributes?.POSITION, true);
      const base = result.points.length;
      for (let index = 0; index < position.a.count; index++) {
        const start = position.start + index * position.stride;
        result.vertex(transform([0, 4, 8].map(offset => position.buf.getFloat32(start + offset, true)), chain));
      }
      const indices = primitive.indices === undefined ? null : accessor(primitive.indices, false);
      const count = indices?.a.count ?? position.a.count;
      const unit = primitive.mode === 1 ? 2 : 3;
      function vertex(index) {
        let value = index;
        if (indices) {
          const get = {1: "getUint8", 2: "getUint16", 4: "getUint32"}[indices.size];
          value = indices.buf[get](indices.start + index * indices.stride, true);
        }
        if (value >= position.a.count) throw new Error("geometry");
        return base + value;
      }
      for (let index = 0; index + unit <= count; index += unit) {
        result.path(Array.from({length: unit}, (_, i) => vertex(index + i)), unit === 3);
      }
    }
  }
  const roots = document.scenes?.[document.scene ?? 0]?.nodes;
  if (!Array.isArray(roots)) throw new Error("geometry");
  let visited = 0;
  function visit(index, chain) {
    const node = document.nodes?.[index];
    if (!node || chain.length >= 32 || ++visited > 4096 || chain.includes(node)) throw new Error("geometry_limit");
    const next = [node, ...chain];
    if (node.mesh !== undefined) mesh(node.mesh, next);
    for (const child of node.children ?? []) visit(child, next);
  }
  for (const id of roots) visit(id, []);
}

export function readModel(data, suffix) {
  const result = geometry();
  if (suffix === ".obj") obj(data, result);
  else if (suffix === ".stl") stl(data, result);
  else if (suffix === ".dxf") dxf(data, result);
  else gltf(data, suffix === ".glb", result);
  if (!result.edges.length) throw new Error("geometry");
  return {kind: suffix === ".dxf" ? "drawing" : "model", points: result.points, edges: result.edges};
}

export function drawModel(canvas, preview, yaw = 0.52, pitch = -0.35) {
  const ctx = canvas.getContext("2d");
  const {width, height} = canvas;
  const projected = preview.points.map(([x, y, z]) => {
    if (preview.kind === "drawing") return [x, y];
    const a = x * Math.cos(yaw) - z * Math.sin(yaw);
    const b = x * Math.sin(yaw) + z * Math.cos(yaw);
    return [a, y * Math.cos(pitch) - b * Math.sin(pitch)];
  });
  const min = [Infinity, Infinity], max = [-Infinity, -Infinity];
  for (const [x, y] of projected) {
    min[0] = Math.min(min[0], x);
    min[1] = Math.min(min[1], y);
    max[0] = Math.max(max[0], x);
    max[1] = Math.max(max[1], y);
  }
  const ratio = 0.88 * Math.min(width / (max[0] - min[0] || 1), height / (max[1] - min[1] || 1));
  const centre = min.map((value, i) => (value + max[i]) / 2);
  ctx.clearRect(0, 0, width, height);
  ctx.strokeStyle = "#075b55";
  ctx.lineWidth = Math.max(0.8, width / 900);
  ctx.beginPath();
  for (const [a, b] of preview.edges) {
    const [x, y] = projected[a], [x2, y2] = projected[b];
    ctx.moveTo(width / 2 + (x - centre[0]) * ratio, height / 2 - (y - centre[1]) * ratio);
    ctx.lineTo(width / 2 + (x2 - centre[0]) * ratio, height / 2 - (y2 - centre[1]) * ratio);
  }
  ctx.stroke();
}
