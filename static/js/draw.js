import { dom } from "./state.js";

let isDrawing = false;
let drawLastPt = null;

export function ensureDrawCanvasSize(w, h) {
  if (!w || !h) return;
  const { drawCanvas, drawCtx } = dom;
  if (drawCanvas.width === w && drawCanvas.height === h) return;
  const snapshot = document.createElement("canvas");
  snapshot.width = drawCanvas.width;
  snapshot.height = drawCanvas.height;
  snapshot.getContext("2d").drawImage(drawCanvas, 0, 0);
  drawCanvas.width = w;
  drawCanvas.height = h;
  drawCtx.drawImage(snapshot, 0, 0, w, h);
}

export function clearDrawCanvas() {
  const { drawCanvas, drawCtx } = dom;
  drawCtx.clearRect(0, 0, drawCanvas.width, drawCanvas.height);
}

function clientToCanvasXY(ev) {
  const { drawCanvas } = dom;
  const rect = drawCanvas.getBoundingClientRect();
  const cw = drawCanvas.width || 1;
  const ch = drawCanvas.height || 1;
  const elemRatio = rect.width / Math.max(1, rect.height);
  const contentRatio = cw / ch;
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
  return {
    x: ((ev.clientX - rect.left - offX) / Math.max(1, drawW)) * cw,
    y: ((ev.clientY - rect.top - offY) / Math.max(1, drawH)) * ch,
  };
}

function endDrawStroke(ev) {
  if (!isDrawing) return;
  isDrawing = false;
  drawLastPt = null;
  if (ev && ev.pointerId !== undefined) {
    try {
      dom.drawCanvas.releasePointerCapture(ev.pointerId);
    } catch {
      // ignore if capture was already released
    }
  }
}

export function initDraw() {
  const { drawCanvas, drawCtx, inputDrawColor, inputDrawWidth, btnClearDraw, webrtcVideo } = dom;
  const swatches = Array.from(document.querySelectorAll(".swatch"));

  function syncSwatches(color) {
    const target = String(color || "").toLowerCase();
    for (const btn of swatches) {
      btn.classList.toggle("is-selected", (btn.dataset.color || "").toLowerCase() === target);
    }
  }

  for (const btn of swatches) {
    btn.addEventListener("click", () => {
      const color = btn.dataset.color || "#ff3b30";
      inputDrawColor.value = color;
      syncSwatches(color);
    });
  }

  inputDrawColor.addEventListener("input", () => syncSwatches(inputDrawColor.value));
  syncSwatches(inputDrawColor.value);

  btnClearDraw.addEventListener("click", clearDrawCanvas);

  webrtcVideo.addEventListener("loadedmetadata", () => {
    ensureDrawCanvasSize(webrtcVideo.videoWidth, webrtcVideo.videoHeight);
  });

  drawCanvas.addEventListener("pointerdown", (ev) => {
    if (ev.button !== 0 && ev.pointerType === "mouse") return;
    ev.preventDefault();
    isDrawing = true;
    try {
      drawCanvas.setPointerCapture(ev.pointerId);
    } catch {
      // ignore capture failure on synthetic pointers
    }
    const pt = clientToCanvasXY(ev);
    drawLastPt = pt;
    const w = Math.max(1, Math.min(20, Number(inputDrawWidth.value || 2)));
    drawCtx.fillStyle = inputDrawColor.value || "#ff3b30";
    drawCtx.beginPath();
    drawCtx.arc(pt.x, pt.y, w * 0.5, 0, Math.PI * 2);
    drawCtx.fill();
  });

  drawCanvas.addEventListener("pointermove", (ev) => {
    if (!isDrawing || !drawLastPt) return;
    ev.preventDefault();
    const pt = clientToCanvasXY(ev);
    const w = Math.max(1, Math.min(20, Number(inputDrawWidth.value || 2)));
    drawCtx.strokeStyle = inputDrawColor.value || "#ff3b30";
    drawCtx.lineWidth = w;
    drawCtx.lineCap = "round";
    drawCtx.lineJoin = "round";
    drawCtx.beginPath();
    drawCtx.moveTo(drawLastPt.x, drawLastPt.y);
    drawCtx.lineTo(pt.x, pt.y);
    drawCtx.stroke();
    drawLastPt = pt;
  });

  drawCanvas.addEventListener("pointerup", endDrawStroke);
  drawCanvas.addEventListener("pointercancel", endDrawStroke);
}
