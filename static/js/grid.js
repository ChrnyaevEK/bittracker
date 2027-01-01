import { dom } from "./state.js";

const STORAGE_KEY = "bittracker.gridType";
const VALID_MODES = new Set([
  "off",
  "thirds",
  "quad",
  "fine",
  "crosshair",
  "reticle",
  "diagonals",
]);

let currentMode = "off";
let resizeObserver = null;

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

function computeContentRect(width, height) {
  const { cw, ch } = getActiveMediaSize();
  const elemRatio = width / Math.max(1, height);
  const contentRatio = cw / Math.max(1, ch);
  let drawW = width;
  let drawH = height;
  let offX = 0;
  let offY = 0;
  if (elemRatio > contentRatio) {
    drawW = height * contentRatio;
    offX = (width - drawW) * 0.5;
  } else {
    drawH = width / contentRatio;
    offY = (height - drawH) * 0.5;
  }
  return { offX, offY, drawW, drawH };
}

function snap(v) {
  return Math.round(v) + 0.5;
}

function strokeDual(ctx, drawPaths, fgAlpha = 0.68, bgAlpha = 0.38) {
  ctx.save();
  ctx.lineWidth = 3;
  ctx.strokeStyle = `rgba(0, 0, 0, ${bgAlpha})`;
  ctx.beginPath();
  drawPaths(ctx);
  ctx.stroke();

  ctx.lineWidth = 1;
  ctx.strokeStyle = `rgba(255, 255, 255, ${fgAlpha})`;
  ctx.beginPath();
  drawPaths(ctx);
  ctx.stroke();
  ctx.restore();
}

function drawRegularGrid(ctx, r, divisions) {
  strokeDual(ctx, (c) => {
    for (let i = 1; i < divisions; i++) {
      const x = snap(r.offX + (r.drawW * i) / divisions);
      const y = snap(r.offY + (r.drawH * i) / divisions);
      c.moveTo(x, r.offY);
      c.lineTo(x, r.offY + r.drawH);
      c.moveTo(r.offX, y);
      c.lineTo(r.offX + r.drawW, y);
    }
  });
}

function drawCrosshair(ctx, r) {
  const cx = snap(r.offX + r.drawW * 0.5);
  const cy = snap(r.offY + r.drawH * 0.5);
  const tickStep = Math.max(16, Math.round(Math.min(r.drawW, r.drawH) / 16));
  const tickLen = 5;

  strokeDual(ctx, (c) => {
    c.moveTo(cx, r.offY);
    c.lineTo(cx, r.offY + r.drawH);
    c.moveTo(r.offX, cy);
    c.lineTo(r.offX + r.drawW, cy);

    for (let d = tickStep; d < r.drawW * 0.5; d += tickStep) {
      const lx = snap(cx - d);
      const rx = snap(cx + d);
      c.moveTo(lx, cy - tickLen);
      c.lineTo(lx, cy + tickLen);
      c.moveTo(rx, cy - tickLen);
      c.lineTo(rx, cy + tickLen);
    }
    for (let d = tickStep; d < r.drawH * 0.5; d += tickStep) {
      const ty = snap(cy - d);
      const by = snap(cy + d);
      c.moveTo(cx - tickLen, ty);
      c.lineTo(cx + tickLen, ty);
      c.moveTo(cx - tickLen, by);
      c.lineTo(cx + tickLen, by);
    }
  });
}

function drawReticle(ctx, r) {
  const cx = r.offX + r.drawW * 0.5;
  const cy = r.offY + r.drawH * 0.5;
  const cxS = snap(cx);
  const cyS = snap(cy);
  const maxR = Math.min(r.drawW, r.drawH) * 0.45;
  const rings = [0.16, 0.35, 0.62, 0.92];
  const gap = 8;

  strokeDual(ctx, (c) => {
    for (const frac of rings) {
      const rad = maxR * frac;
      c.moveTo(cx + rad, cy);
      c.arc(cx, cy, rad, 0, Math.PI * 2);
    }

    // Axis lines with small center gap so the target stays unobstructed.
    c.moveTo(r.offX, cyS);
    c.lineTo(cx - gap, cyS);
    c.moveTo(cx + gap, cyS);
    c.lineTo(r.offX + r.drawW, cyS);

    c.moveTo(cxS, r.offY);
    c.lineTo(cxS, cy - gap);
    c.moveTo(cxS, cy + gap);
    c.lineTo(cxS, r.offY + r.drawH);

    c.moveTo(cxS - 3, cyS);
    c.lineTo(cxS + 3, cyS);
    c.moveTo(cxS, cyS - 3);
    c.lineTo(cxS, cyS + 3);
  });
}

function drawDiagonals(ctx, r) {
  const cx = snap(r.offX + r.drawW * 0.5);
  const cy = snap(r.offY + r.drawH * 0.5);

  strokeDual(ctx, (c) => {
    c.moveTo(r.offX, r.offY);
    c.lineTo(r.offX + r.drawW, r.offY + r.drawH);
    c.moveTo(r.offX + r.drawW, r.offY);
    c.lineTo(r.offX, r.offY + r.drawH);

    c.moveTo(cx, r.offY);
    c.lineTo(cx, r.offY + r.drawH);
    c.moveTo(r.offX, cy);
    c.lineTo(r.offX + r.drawW, cy);
  });
}

export function renderGrid() {
  const { gridCanvas, gridCtx, videoStage } = dom;
  if (!gridCanvas || !gridCtx || !videoStage) return;

  const rect = videoStage.getBoundingClientRect();
  const w = Math.max(1, Math.round(rect.width));
  const h = Math.max(1, Math.round(rect.height));
  const dpr = Math.max(1, Math.min(2, window.devicePixelRatio || 1));
  const targetW = Math.round(w * dpr);
  const targetH = Math.round(h * dpr);

  if (gridCanvas.width !== targetW || gridCanvas.height !== targetH) {
    gridCanvas.width = targetW;
    gridCanvas.height = targetH;
  }

  gridCtx.setTransform(dpr, 0, 0, dpr, 0, 0);
  gridCtx.clearRect(0, 0, w, h);

  if (currentMode === "off") return;

  const r = computeContentRect(w, h);
  gridCtx.save();
  gridCtx.beginPath();
  gridCtx.rect(r.offX, r.offY, r.drawW, r.drawH);
  gridCtx.clip();

  switch (currentMode) {
    case "thirds":
      drawRegularGrid(gridCtx, r, 3);
      break;
    case "quad":
      drawRegularGrid(gridCtx, r, 4);
      break;
    case "fine":
      drawRegularGrid(gridCtx, r, 8);
      break;
    case "crosshair":
      drawCrosshair(gridCtx, r);
      break;
    case "reticle":
      drawReticle(gridCtx, r);
      break;
    case "diagonals":
      drawDiagonals(gridCtx, r);
      break;
    default:
      break;
  }

  gridCtx.restore();
}

export function setGridMode(mode, save = true) {
  const next = VALID_MODES.has(mode) ? mode : "off";
  currentMode = next;
  if (dom.gridTypeSelect && dom.gridTypeSelect.value !== next) {
    dom.gridTypeSelect.value = next;
  }
  if (save) {
    try {
      localStorage.setItem(STORAGE_KEY, next);
    } catch {
      // ignore storage errors in restricted contexts
    }
  }
  renderGrid();
}

export function initGrid() {
  if (!dom.gridCanvas || !dom.gridTypeSelect) return;

  let saved = "off";
  try {
    saved = localStorage.getItem(STORAGE_KEY) || "off";
  } catch {
    saved = "off";
  }
  setGridMode(saved, false);

  dom.gridTypeSelect.addEventListener("change", () => {
    setGridMode(dom.gridTypeSelect.value, true);
  });

  window.addEventListener("resize", renderGrid);
  if (dom.webrtcVideo) {
    dom.webrtcVideo.addEventListener("loadedmetadata", renderGrid);
  }
  if (typeof ResizeObserver === "function" && dom.videoStage) {
    resizeObserver = new ResizeObserver(() => renderGrid());
    resizeObserver.observe(dom.videoStage);
  }
}
