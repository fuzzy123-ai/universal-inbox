const FULL = {left: 0, top: 0, right: 1, bottom: 1};
const DEFAULT_VIEW = {x: 0.5, y: 0.5, zoom: 1, angle: 0};
const MIN_SIDE = 0.15;
const RAD = Math.PI / 180;
const clamp = (value, min, max) => Math.max(min, Math.min(max, value));

export function suggestCrop(canvas) {
  const n = 120;
  const sample = document.createElement("canvas");
  sample.width = sample.height = n;
  const ctx = sample.getContext("2d", {willReadFrequently: true});
  ctx.drawImage(canvas, 0, 0, n, n);
  const {data} = ctx.getImageData(0, 0, n, n);
  const shade = (x, y) => {
    const i = (y * n + x) * 4;
    return (data[i] * 3 + data[i + 1] * 6 + data[i + 2]) / 10;
  };
  const edge = [];
  const center = [];
  for (let y = 0; y < n; y += 3) {
    for (let x = 0; x < n; x += 3) {
      if (x < 6 || y < 6 || x >= n - 6 || y >= n - 6) edge.push(shade(x, y));
      if (x >= 36 && x < 84 && y >= 36 && y < 84) center.push(shade(x, y));
    }
  }
  const middle = values => values.sort((a, b) => a - b)[values.length >> 1];
  const paper = middle(center);
  const background = middle(edge);
  if (paper < 130 || paper - background < 42) return null;
  const cutoff = background + (paper - background) * 0.62;
  const rows = new Uint8Array(n);
  const columns = new Uint8Array(n);
  for (let y = 0; y < n; y++) {
    for (let x = 0; x < n; x++) {
      if (shade(x, y) >= cutoff) {
        rows[y]++;
        columns[x]++;
      }
    }
  }
  function bounds(values) {
    const pixels = Array.from(values, (count, index) => ({count, index})).filter(({count}) => count >= n * 0.42);
    const first = pixels[0]?.index;
    const last = pixels.at(-1)?.index;
    if (first === undefined || last - first < 0.4 * n || first >= n * 0.35 || last <= n * 0.65
        || pixels.length < (last - first) * 0.9) return null;
    return [Math.max(0, (first - 3) / n), Math.min(1, (last + 4) / n)];
  }
  const x = bounds(columns);
  const y = bounds(rows);
  if (!x || !y || (x[1] - x[0]) * (y[1] - y[0]) > 0.95) return null;
  return {left: x[0], top: y[0], right: x[1], bottom: y[1]};
}

function rotateRect(rect, turn) {
  let {left, top, right, bottom} = rect;
  for (let rotation = 0; rotation < turn; rotation += 90) {
    [left, top, right, bottom] = [1 - bottom, left, 1 - top, right];
  }
  return {left, top, right, bottom};
}

function rotateVector(x, y, angle) {
  const cos = Math.cos(angle);
  const sin = Math.sin(angle);
  return {x: x * cos - y * sin, y: x * sin + y * cos};
}

function rotateView(view, turn) {
  let {x, y} = view;
  for (let rotation = 0; rotation < turn; rotation += 90) {
    [x, y] = [1 - y, x];
  }
  return {...view, x, y};
}

function drawPhoto(ctx, job, view) {
  const {width, height, source, turn, image} = job;
  ctx.save();
  ctx.translate(view.x * width, view.y * height);
  ctx.rotate(view.angle);
  ctx.scale(view.zoom, view.zoom);
  ctx.rotate(turn * RAD);
  ctx.drawImage(image, -source.width / 2, -source.height / 2, source.width, source.height);
  ctx.restore();
}

function positionPhoto(job, view, from, to, ratio, angle) {
  const zoom = clamp(view.zoom * ratio, 0.4, 5);
  const scale = zoom / view.zoom;
  const offset = rotateVector(view.x * job.width - from.x, view.y * job.height - from.y, angle);
  const rotation = view.angle + angle;
  return {
    x: clamp((to.x + offset.x * scale) / job.width, -1, 2),
    y: clamp((to.y + offset.y * scale) / job.height, -1, 2),
    zoom,
    angle: Math.atan2(Math.sin(rotation), Math.cos(rotation)),
  };
}

async function withImage(blob, draw) {
  const url = URL.createObjectURL(blob);
  try {
    const image = new Image();
    image.src = url;
    await image.decode();
    return await draw(image);
  } finally {
    URL.revokeObjectURL(url);
  }
}

async function cropPage(job) {
  const {page, rect, source, turn, view} = job;
  const {left, top, right, bottom} = rect;
  if (left === 0 && top === 0 && right === 1 && bottom === 1
      && Object.keys(DEFAULT_VIEW).every(key => view[key] === DEFAULT_VIEW[key])) {
    return {...page, ...source, source: null, crop: null};
  }
  const spanX = (right - left) * job.width;
  const spanY = (bottom - top) * job.height;
  const visibleWidth = Math.max(1, Math.round(spanX));
  const visibleHeight = Math.max(1, Math.round(spanY));
  const [width, height] = turn % 180 ? [visibleHeight, visibleWidth] : [visibleWidth, visibleHeight];
  const canvas = document.createElement("canvas");
  canvas.width = width;
  canvas.height = height;
  try {
    const ctx = canvas.getContext("2d", {alpha: false});
    ctx.fillStyle = "#fff";
    ctx.fillRect(0, 0, width, height);
    // The PDF still applies the scanner's quarter-turn. Map the visible frame back to its JPEG.
    ctx.translate(width / 2, height / 2);
    ctx.rotate(-turn * RAD);
    ctx.scale(visibleWidth / spanX, visibleHeight / spanY);
    ctx.translate(-(left + right) * job.width / 2, -(top + bottom) * job.height / 2);
    drawPhoto(ctx, job, view);
    const jpeg = await new Promise(resolve => canvas.toBlob(resolve, "image/jpeg", 0.9));
    if (jpeg?.type !== "image/jpeg") throw new Error("image");
    return {...page, source, crop: {rect: {...rect}, view: {...view}, turn}, jpeg, width, height};
  } finally {
    canvas.width = canvas.height = 0;
  }
}

export function connectCrop(element) {
  const dialog = element("scan-crop-dialog");
  const canvas = element("crop-image");
  const stage = element("crop-stage");
  const frame = element("crop-frame");
  const apply = element("crop-apply");
  const cancel = element("crop-cancel");
  const suggest = element("crop-suggest");
  const reset = element("crop-reset");
  const feedback = element("crop-feedback");
  const alignment = element("crop-alignment");
  const pointers = new Map();
  const number = new Intl.NumberFormat("de-DE");
  let gesture;
  let paintPending = 0;
  let current;

  function showFrame() {
    const rect = current.rect;
    frame.style.left = (rect.left * 100) + "%";
    frame.style.top = (rect.top * 100) + "%";
    frame.style.width = ((rect.right - rect.left) * 100) + "%";
    frame.style.height = ((rect.bottom - rect.top) * 100) + "%";
  }

  function paint() {
    paintPending = 0;
    if (!current?.image) return;
    const {width, height, view} = current;
    const ctx = canvas.getContext("2d", {alpha: false});
    ctx.setTransform(1, 0, 0, 1, 0, 0);
    ctx.fillStyle = "#fff";
    ctx.fillRect(0, 0, canvas.width, canvas.height);
    ctx.scale(canvas.width / width, canvas.height / height);
    drawPhoto(ctx, current, view);
    alignment.textContent = number.format(Math.round(view.angle / RAD)) + "° · " + number.format(Math.round(view.zoom * 100)) + " %";
  }

  function showPhoto(view) {
    current.view = view;
    if (!paintPending) paintPending = requestAnimationFrame(paint);
  }

  function adjust(horizontal, vertical, x, y) {
    const rect = current.rect;
    rect[horizontal] = horizontal === "left" ? clamp(x, 0, rect.right - MIN_SIDE) : clamp(x, rect.left + MIN_SIDE, 1);
    rect[vertical] = vertical === "top" ? clamp(y, 0, rect.bottom - MIN_SIDE) : clamp(y, rect.top + MIN_SIDE, 1);
    showFrame();
  }

  function point(event) {
    const bounds = stage.getBoundingClientRect();
    return {x: (event.clientX - bounds.left) * current.width / bounds.width,
      y: (event.clientY - bounds.top) * current.height / bounds.height};
  }

  function pose() {
    const [first, second] = pointers.values();
    if (!second) return {...first, distance: 1, angle: 0};
    const x = second.x - first.x;
    const y = second.y - first.y;
    return {x: (first.x + second.x) / 2, y: (first.y + second.y) / 2,
      distance: Math.max(1, Math.hypot(x, y)), angle: Math.atan2(y, x)};
  }

  function startGesture(corner = null) {
    gesture = pointers.size && {pose: pose(), view: current.view, rect: {...current.rect}, corner};
    frame.toggleAttribute("data-aligning", pointers.size === 2 && !current.busy);
  }

  stage.addEventListener("pointerdown", event => {
    if (!current || current.busy || event.button !== 0 || pointers.size === 2) return;
    const corner = pointers.size ? null : event.target.closest("[data-corner]")?.dataset.corner;
    pointers.set(event.pointerId, point(event));
    stage.setPointerCapture(event.pointerId);
    startGesture(corner);
  });
  stage.addEventListener("pointermove", event => {
    if (!current || current.busy || !pointers.has(event.pointerId)) return;
    pointers.set(event.pointerId, point(event));
    const now = pose();
    const start = gesture.pose;
    if (gesture.corner) {
      const [horizontal, vertical] = gesture.corner.split(" ");
      adjust(horizontal, vertical, gesture.rect[horizontal] + (now.x - start.x) / current.width,
        gesture.rect[vertical] + (now.y - start.y) / current.height);
    } else {
      showPhoto(positionPhoto(current, gesture.view, start, now, now.distance / start.distance, now.angle - start.angle));
    }
  });
  for (const name of ["pointerup", "pointercancel", "lostpointercapture"]) {
    stage.addEventListener(name, event => {
      if (pointers.delete(event.pointerId)) startGesture();
    });
  }

  const arrowStep = {ArrowLeft: [-1, 0], ArrowRight: [1, 0], ArrowUp: [0, -1], ArrowDown: [0, 1]};
  canvas.addEventListener("keydown", event => {
    if (!current || current.busy || pointers.size || event.altKey || event.ctrlKey || event.metaKey) return;
    const key = event.key.toLowerCase();
    const direction = Object.hasOwn(arrowStep, event.key) ? arrowStep[event.key] : null;
    if (!direction && !["+", "-", "q", "e"].includes(key)) return;
    event.preventDefault();
    const from = {x: current.width / 2, y: current.height / 2};
    const speed = event.shiftKey ? 5 : 1;
    const to = direction ? {x: from.x + direction[0] * speed * current.width * 0.015,
      y: from.y + direction[1] * speed * current.height * 0.015} : from;
    const zoom = key === "+" ? 1.08 : key === "-" ? 1 / 1.08 : 1;
    const rotation = key === "q" ? -RAD * speed : key === "e" ? RAD * speed : 0;
    showPhoto(positionPhoto(current, current.view, from, to, zoom, rotation));
  });

  for (const handle of frame.querySelectorAll("button")) {
    const [horizontal, vertical] = handle.dataset.corner.split(" ");
    handle.addEventListener("keydown", event => {
      if (!current || current.busy || pointers.size || !Object.hasOwn(arrowStep, event.key)) return;
      event.preventDefault();
      const step = event.shiftKey ? 0.05 : 0.01;
      const [x, y] = arrowStep[event.key];
      adjust(horizontal, vertical, current.rect[horizontal] + x * step, current.rect[vertical] + y * step);
    });
  }
  suggest.addEventListener("click", () => {
    if (!current?.page.suggestion || current.busy || pointers.size) return;
    current.rect = rotateRect(current.page.suggestion, current.page.turn);
    showFrame();
    showPhoto({...DEFAULT_VIEW});
  });
  reset.addEventListener("click", () => {
    if (!current || current.busy || pointers.size) return;
    current.rect = {...FULL};
    showFrame();
    showPhoto({...DEFAULT_VIEW});
    feedback.textContent = "";
  });
  cancel.addEventListener("click", () => { if (!current?.busy) dialog.close(); });
  dialog.addEventListener("cancel", event => { if (current?.busy) event.preventDefault(); });
  dialog.addEventListener("close", () => {
    pointers.clear();
    gesture = null;
    frame.removeAttribute("data-aligning");
    cancelAnimationFrame(paintPending);
    paintPending = 0;
    current = null;
    canvas.width = canvas.height = 0;
  });
  apply.addEventListener("click", async () => {
    if (!current || current.busy || pointers.size) return;
    const job = current;
    job.busy = apply.disabled = cancel.disabled = true;
    feedback.textContent = "Zuschnitt wird angewendet …";
    try {
      const edited = await cropPage(job);
      if (current !== job) return;
      if (job.accept(edited)) dialog.close();
      else feedback.textContent = "Das PDF wäre nach dem Zuschnitt zu groß. Wähle einen kleineren Ausschnitt.";
    } catch {
      feedback.textContent = "Der Zuschnitt konnte nicht übernommen werden.";
    } finally {
      job.busy = apply.disabled = cancel.disabled = false;
    }
  });

  return async (page, accept) => {
    if (current || dialog.open) return;
    const source = page.source || {jpeg: page.jpeg, width: page.width, height: page.height};
    const turn = page.turn;
    const [width, height] = turn % 180 ? [source.height, source.width] : [source.width, source.height];
    const delta = (turn - (page.crop?.turn || 0) + 360) % 360;
    const rect = rotateRect(page.crop?.rect || page.suggestion || FULL, delta);
    const view = rotateView(page.crop?.view || DEFAULT_VIEW, delta);
    const job = {page, accept, rect, view, source, turn, width, height, busy: true};
    current = job;
    feedback.textContent = page.suggestion && !page.crop ? "Ausschnitt vorgeschlagen." : "";
    suggest.hidden = !page.suggestion;
    apply.disabled = true;
    try {
      job.image = await withImage(source.jpeg, image => image);
      if (current !== job) return;
      const scale = Math.min(1, 480 / Math.max(width, height));
      canvas.width = Math.max(1, Math.round(width * scale));
      canvas.height = Math.max(1, Math.round(height * scale));
      stage.style.width = canvas.width + "px";
      job.busy = apply.disabled = false;
      showFrame();
      paint();
      dialog.showModal();
    } catch {
      if (current === job) current = null;
      throw new Error("image");
    }
  };
}
