import { dom } from "./state.js";

let nextBarId = 1;
const xBars = []; // vertical lines positioned along X (0..1)
const yBars = []; // horizontal lines positioned along Y (0..1)
let activeDrag = null;
let resizeObserver = null;
let lastContentRect = { offX: 0, offY: 0, drawW: 640, drawH: 480, cw: 640, ch: 480 };

function getActiveMediaSize() {
  const { webrtcVideo, streamCanvas, traceCanvas, drawCanvas } = dom;
  if (webrtcVideo && webrtcVideo.style.display !== "none" && webrtcVideo.videoWidth > 0) {
    return { cw: webrtcVideo.videoWidth, ch: webrtcVideo.videoHeight };
  }
  if (streamCanvas && streamCanvas.style.display !== "none" && streamCanvas.width > 0) {
    return { cw: streamCanvas.width, ch: streamCanvas.height };
  }
  if (traceCanvas && traceCanvas.style.display !== "none" && traceCanvas.width > 0) {
    return { cw: traceCanvas.width, ch: traceCanvas.height };
  }
  return {
    cw: drawCanvas.width || 640,
    ch: drawCanvas.height || 480,
  };
}

function computeContentRect() {
  const stage = dom.videoStage;
  const rect = stage.getBoundingClientRect();
  const { cw, ch } = getActiveMediaSize();
  const elemRatio = rect.width / Math.max(1, rect.height);
  const contentRatio = cw / Math.max(1, ch);
  let drawW = rect.width;
  let drawH = rect.height;
  let offX = 0;
  let offY = 0;
  if (elemRatio > contentRatio) {
    drawW = rect.height * contentRatio;
    offX = (rect.width - drawW) * 0.5;
  } else {
    drawH = rect.width / contentRatio;
    offY = (rect.height - drawH) * 0.5;
  }
  lastContentRect = { offX, offY, drawW, drawH, cw, ch };
  return lastContentRect;
}

function clamp01(v) {
  return Math.max(0, Math.min(1, v));
}

function pickInitialPos(list) {
  const candidates = [0.5, 0.35, 0.65, 0.25, 0.75, 0.15, 0.85];
  for (const c of candidates) {
    if (!list.some((b) => Math.abs(b.pos - c) < 0.04)) return c;
  }
  return clamp01(0.2 + ((list.length * 0.13) % 0.6));
}

function formatReadout(axis, pos, rect) {
  const maxPx = axis === "x" ? rect.cw : rect.ch;
  const px = Math.round(pos * maxPx);
  return axis.toUpperCase() + ":" + px;
}

function updateBarVisual(bar) {
  const r = lastContentRect;
  const stageW = dom.videoStage ? dom.videoStage.clientWidth || r.drawW + r.offX * 2 : r.drawW + r.offX * 2;
  const stageH = dom.videoStage ? dom.videoStage.clientHeight || r.drawH + r.offY * 2 : r.drawH + r.offY * 2;
  if (bar.axis === "x") {
    const px = Math.round(r.offX + bar.pos * r.drawW);
    const removePx = Math.max(12, Math.min(stageW - 42, px));
    bar.lineEl.style.left = px + "px";
    bar.lineEl.style.top = Math.round(r.offY) + "px";
    bar.lineEl.style.height = Math.round(r.drawH) + "px";
    bar.handleEl.style.left = px + "px";
    bar.removeEl.style.left = removePx + "px";
  } else {
    const py = Math.round(r.offY + bar.pos * r.drawH);
    const removePy = Math.max(12, Math.min(stageH - 42, py));
    bar.lineEl.style.top = py + "px";
    bar.lineEl.style.left = Math.round(r.offX) + "px";
    bar.lineEl.style.width = Math.round(r.drawW) + "px";
    bar.handleEl.style.top = py + "px";
    bar.removeEl.style.top = removePy + "px";
  }
  const label = formatReadout(bar.axis, bar.pos, r);
  bar.handleEl.title = label + " (drag or use arrow keys)";
  bar.handleEl.setAttribute("aria-label", bar.axis.toUpperCase() + " level bar at " + label);
  if (bar.tipEl) bar.tipEl.textContent = label;
}

export function layoutLevelBars() {
  computeContentRect();
  for (const bar of xBars) updateBarVisual(bar);
  for (const bar of yBars) updateBarVisual(bar);
}

function removeBar(bar) {
  const list = bar.axis === "x" ? xBars : yBars;
  const idx = list.indexOf(bar);
  if (idx >= 0) list.splice(idx, 1);
  bar.lineEl.remove();
  bar.handleEl.remove();
  bar.removeEl.remove();
}

function startDrag(bar, ev) {
  if (ev.button !== 0 && ev.pointerType === "mouse") return;
  ev.preventDefault();
  ev.stopPropagation();
  computeContentRect();
  activeDrag = { bar, pointerId: ev.pointerId };
  bar.handleEl.classList.add("is-dragging");
  bar.lineEl.classList.add("is-dragging");
  if (bar.tipEl) bar.tipEl.textContent = formatReadout(bar.axis, bar.pos, lastContentRect);
  try {
    bar.handleEl.setPointerCapture(ev.pointerId);
  } catch {
    // ignore synthetic pointer capture failure
  }
}

function moveDrag(ev) {
  if (!activeDrag || ev.pointerId !== activeDrag.pointerId) return;
  ev.preventDefault();
  const { bar } = activeDrag;
  const stageRect = dom.videoStage.getBoundingClientRect();
  const r = computeContentRect();
  if (bar.axis === "x") {
    bar.pos = clamp01((ev.clientX - stageRect.left - r.offX) / Math.max(1, r.drawW));
  } else {
    bar.pos = clamp01((ev.clientY - stageRect.top - r.offY) / Math.max(1, r.drawH));
  }
  updateBarVisual(bar);
}

function endDrag(ev) {
  if (!activeDrag) return;
  if (ev && ev.pointerId !== undefined && ev.pointerId !== activeDrag.pointerId) return;
  const { bar, pointerId } = activeDrag;
  bar.handleEl.classList.remove("is-dragging");
  bar.lineEl.classList.remove("is-dragging");
  try {
    bar.handleEl.releasePointerCapture(pointerId);
  } catch {
    // ignore if already released
  }
  activeDrag = null;
}

function addBar(axis) {
  const list = axis === "x" ? xBars : yBars;
  const id = nextBarId++;
  const pos = pickInitialPos(list);

  const lineEl = document.createElement("div");
  lineEl.className = "level-line level-line-" + axis;
  lineEl.dataset.barId = String(id);
  dom.levelsLayer.appendChild(lineEl);

  const handleEl = document.createElement("button");
  handleEl.type = "button";
  handleEl.className = "level-handle level-handle-" + axis;
  handleEl.dataset.barId = String(id);

  const tipEl = document.createElement("span");
  tipEl.className = "level-tip";
  handleEl.appendChild(tipEl);

  const removeEl = document.createElement("button");
  removeEl.type = "button";
  removeEl.className = "level-remove level-remove-" + axis;
  removeEl.textContent = "\u2212";
  removeEl.title = "Remove " + axis.toUpperCase() + " level bar";
  removeEl.setAttribute("aria-label", "Remove " + axis.toUpperCase() + " level bar");

  const bar = { id, axis, pos, lineEl, handleEl, removeEl, tipEl };
  list.push(bar);

  handleEl.addEventListener("pointerdown", (ev) => startDrag(bar, ev));
  handleEl.addEventListener("pointermove", moveDrag);
  handleEl.addEventListener("pointerup", endDrag);
  handleEl.addEventListener("pointercancel", endDrag);
  handleEl.addEventListener("keydown", (ev) => {
    const stepPx = ev.shiftKey ? 10 : 1;
    const r = computeContentRect();
    let delta = 0;
    if (axis === "x") {
      if (ev.key === "ArrowLeft") delta = -stepPx / Math.max(1, r.cw);
      else if (ev.key === "ArrowRight") delta = stepPx / Math.max(1, r.cw);
    } else {
      if (ev.key === "ArrowUp") delta = -stepPx / Math.max(1, r.ch);
      else if (ev.key === "ArrowDown") delta = stepPx / Math.max(1, r.ch);
    }
    if (delta !== 0) {
      ev.preventDefault();
      bar.pos = clamp01(bar.pos + delta);
      updateBarVisual(bar);
    } else if (ev.key === "Delete" || ev.key === "Backspace") {
      ev.preventDefault();
      removeBar(bar);
    }
  });

  removeEl.addEventListener("pointerdown", (ev) => {
    ev.stopPropagation();
  });
  removeEl.addEventListener("click", (ev) => {
    ev.stopPropagation();
    removeBar(bar);
  });

  if (axis === "x") {
    dom.railBottom.appendChild(handleEl);
    dom.railTop.appendChild(removeEl);
  } else {
    dom.railRight.appendChild(handleEl);
    dom.railLeft.appendChild(removeEl);
  }

  computeContentRect();
  updateBarVisual(bar);
}

export function initLevelBars() {
  if (!dom.btnAddXBar || !dom.btnAddYBar || !dom.levelsLayer) return;

  dom.btnAddXBar.addEventListener("click", () => addBar("x"));
  dom.btnAddYBar.addEventListener("click", () => addBar("y"));

  window.addEventListener("resize", layoutLevelBars);
  dom.webrtcVideo.addEventListener("loadedmetadata", layoutLevelBars);

  if (typeof ResizeObserver === "function") {
    resizeObserver = new ResizeObserver(() => layoutLevelBars());
    resizeObserver.observe(dom.videoStage);
  }

  computeContentRect();
}
