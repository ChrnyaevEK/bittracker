import { dom, state } from "./state.js";
import { ensureDrawCanvasSize } from "./draw.js";
import { layoutLevelBars } from "./levels.js";
import { renderGrid } from "./grid.js";

let webrtcSupported = typeof RTCPeerConnection === "function";
let webrtcPC = null;
let webrtcActive = false;
let webrtcConnecting = false;
let webrtcConnectTimer = null;
let webrtcRetryTimer = null;
let webrtcLastFrameTs = 0;
let webrtcLastVideoTime = -1;
let webrtcGen = 0;
let frameLoopGen = 0;
let frameLoopActive = false;
let frameSeq = -1;
let frameAbort = null;
let lastFrameAttemptTs = 0;
let consecutiveFrameErrors = 0;
let traceRafId = null;
let latestTargets = [];

function sleepMs(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

function withTimeout(promise, ms, label) {
  return new Promise((resolve, reject) => {
    const id = setTimeout(() => reject(new Error(label + " timeout")), ms);
    promise.then(
      (v) => {
        clearTimeout(id);
        resolve(v);
      },
      (e) => {
        clearTimeout(id);
        reject(e);
      }
    );
  });
}

export function clearTraceCanvas() {
  const { trailCtx, traceCtx, trailCanvas, traceCanvas } = dom;
  trailCtx.imageSmoothingEnabled = false;
  traceCtx.imageSmoothingEnabled = false;
  trailCtx.fillStyle = "#000";
  trailCtx.fillRect(0, 0, trailCanvas.width, trailCanvas.height);
  traceCtx.fillStyle = "#000";
  traceCtx.fillRect(0, 0, traceCanvas.width, traceCanvas.height);
}

export function ensureCanvasSize(w, h) {
  if (!w || !h) return;
  ensureDrawCanvasSize(w, h);
  const { traceCanvas, trailCanvas } = dom;
  if (traceCanvas.width !== w || traceCanvas.height !== h) {
    traceCanvas.width = w;
    traceCanvas.height = h;
    trailCanvas.width = w;
    trailCanvas.height = h;
    clearTraceCanvas();
    layoutLevelBars();
    renderGrid();
  }
}

export function drawVideoSource(src, w, h) {
  ensureDrawCanvasSize(w, h);
  const { streamCanvas, streamCtx } = dom;
  if (streamCanvas.width !== w || streamCanvas.height !== h) {
    streamCanvas.width = w;
    streamCanvas.height = h;
    streamCtx.imageSmoothingEnabled = false;
    layoutLevelBars();
    renderGrid();
  }
  streamCtx.drawImage(src, 0, 0);
}

export function stopFrameLoop() {
  frameLoopGen += 1;
  frameLoopActive = false;
  if (frameAbort) {
    frameAbort.abort();
    frameAbort = null;
  }
  dom.streamFallback.classList.remove("visible");
}

async function decodeAndDrawBlob(blob, gen) {
  if (typeof createImageBitmap === "function") {
    const bitmap = await withTimeout(createImageBitmap(blob), 1500, "bitmap decode");
    try {
      if (gen === frameLoopGen && state.videoEnabled && !state.videoPaused) {
        drawVideoSource(bitmap, bitmap.width, bitmap.height);
      }
    } finally {
      bitmap.close();
    }
    return;
  }

  // Fallback for older browsers without createImageBitmap (strictly timed).
  const url = URL.createObjectURL(blob);
  try {
    await withTimeout(
      new Promise((resolve, reject) => {
        const img = new Image();
        img.onload = () => {
          if (gen === frameLoopGen && state.videoEnabled && !state.videoPaused) {
            drawVideoSource(img, img.naturalWidth || img.width, img.naturalHeight || img.height);
          }
          resolve();
        };
        img.onerror = () => reject(new Error("img decode failed"));
        img.src = url;
      }),
      1500,
      "img decode"
    );
  } finally {
    URL.revokeObjectURL(url);
  }
}

export async function startFrameLoop(forceRestart) {
  if (forceRestart) {
    stopFrameLoop();
    frameSeq = -1;
  } else if (frameLoopActive || !state.videoEnabled || state.videoPaused) {
    return;
  }
  if (!state.videoEnabled || state.videoPaused) return;

  const gen = ++frameLoopGen;
  frameLoopActive = true;
  consecutiveFrameErrors = 0;

  while (gen === frameLoopGen && state.videoEnabled && !state.videoPaused) {
    lastFrameAttemptTs = Date.now();
    const controller = new AbortController();
    frameAbort = controller;
    // Keep timeout armed through BOTH headers fetch AND body blob() read.
    const timeoutId = setTimeout(() => controller.abort(), 2500);
    try {
      const res = await fetch("/frame.jpg?after=" + frameSeq, {
        cache: "no-store",
        signal: controller.signal,
      });
      if (gen !== frameLoopGen || !state.videoEnabled) {
        clearTimeout(timeoutId);
        break;
      }

      if (res.status === 204) {
        clearTimeout(timeoutId);
        consecutiveFrameErrors = 0;
        await sleepMs(20);
        continue;
      }
      if (!res.ok) {
        clearTimeout(timeoutId);
        throw new Error("HTTP " + res.status);
      }

      const seqHeader = res.headers.get("X-Frame-Seq");
      const blob = await res.blob();
      clearTimeout(timeoutId);
      if (gen !== frameLoopGen || !state.videoEnabled) break;

      if (seqHeader !== null) {
        const parsed = Number(seqHeader);
        if (Number.isFinite(parsed)) frameSeq = parsed;
      }

      await decodeAndDrawBlob(blob, gen);
      if (gen !== frameLoopGen || !state.videoEnabled) break;

      consecutiveFrameErrors = 0;
      dom.streamFallback.classList.remove("visible");
    } catch {
      clearTimeout(timeoutId);
      if (gen !== frameLoopGen || !state.videoEnabled) break;
      frameSeq = -1; // next retry pulls newest frame immediately
      consecutiveFrameErrors += 1;
      if (consecutiveFrameErrors >= 2) {
        dom.streamFallback.classList.add("visible");
      }
      await sleepMs(Math.min(800, 100 * consecutiveFrameErrors));
    } finally {
      if (frameAbort === controller) frameAbort = null;
    }
  }
  if (gen === frameLoopGen) frameLoopActive = false;
}

export function stopWebRTC(clearRetry) {
  webrtcGen += 1;
  webrtcActive = false;
  webrtcConnecting = false;
  if (webrtcConnectTimer) {
    clearTimeout(webrtcConnectTimer);
    webrtcConnectTimer = null;
  }
  if (clearRetry && webrtcRetryTimer) {
    clearTimeout(webrtcRetryTimer);
    webrtcRetryTimer = null;
  }
  if (webrtcPC) {
    try {
      webrtcPC.close();
    } catch {
      // ignore close errors
    }
    webrtcPC = null;
  }
  dom.webrtcVideo.srcObject = null;
  dom.webrtcVideo.style.display = "none";
}

function scheduleWebRTCRetry(delayMs) {
  if (!state.videoEnabled || !webrtcSupported || webrtcRetryTimer) return;
  webrtcRetryTimer = setTimeout(() => {
    webrtcRetryTimer = null;
    if (state.videoEnabled && webrtcSupported && !webrtcActive && !webrtcConnecting) {
      startWebRTC();
    }
  }, delayMs);
}

function trackWebRTCVideoFrame(gen) {
  if (typeof dom.webrtcVideo.requestVideoFrameCallback !== "function") return;
  const onFrame = () => {
    if (gen !== webrtcGen || !webrtcActive) return;
    webrtcLastFrameTs = Date.now();
    dom.webrtcVideo.requestVideoFrameCallback(onFrame);
  };
  dom.webrtcVideo.requestVideoFrameCallback(onFrame);
}

function waitForIceComplete(pc, timeoutMs) {
  if (pc.iceGatheringState === "complete") return Promise.resolve();
  return new Promise((resolve) => {
    const timer = setTimeout(resolve, timeoutMs);
    const check = () => {
      if (pc.iceGatheringState === "complete") {
        clearTimeout(timer);
        pc.removeEventListener("icegatheringstatechange", check);
        resolve();
      }
    };
    pc.addEventListener("icegatheringstatechange", check);
  });
}

export async function startWebRTC() {
  if (!state.videoEnabled || !webrtcSupported || webrtcActive || webrtcConnecting) return;
  if (webrtcRetryTimer) {
    clearTimeout(webrtcRetryTimer);
    webrtcRetryTimer = null;
  }

  const gen = ++webrtcGen;
  webrtcConnecting = true;
  const pc = new RTCPeerConnection({ iceServers: [] });
  webrtcPC = pc;

  // If UDP ICE cannot connect (e.g., SSH port forward), stay smoothly on /frame.jpg.
  webrtcConnectTimer = setTimeout(() => {
    if (gen !== webrtcGen || webrtcActive) return;
    stopWebRTC(false);
    if (state.videoEnabled) startFrameLoop(false);
    scheduleWebRTCRetry(10000);
  }, 4000);

  pc.ontrack = (ev) => {
    if (gen !== webrtcGen || !state.videoEnabled) return;
    const stream = ev.streams && ev.streams[0] ? ev.streams[0] : new MediaStream([ev.track]);
    dom.webrtcVideo.srcObject = stream;
    if (!state.videoPaused) dom.webrtcVideo.play().catch(() => {});
  };

  pc.onconnectionstatechange = () => {
    if (gen !== webrtcGen) return;
    const st = pc.connectionState;
    if (st === "connected") {
      if (webrtcConnectTimer) {
        clearTimeout(webrtcConnectTimer);
        webrtcConnectTimer = null;
      }
      webrtcConnecting = false;
      webrtcActive = true;
      webrtcLastFrameTs = Date.now();
      webrtcLastVideoTime = dom.webrtcVideo.currentTime || 0;
      stopFrameLoop();
      if (!state.videoPaused) {
        dom.streamCanvas.style.display = "none";
        dom.traceCanvas.style.display = "none";
        dom.webrtcVideo.style.display = "block";
        trackWebRTCVideoFrame(gen);
      }
      dom.streamFallback.classList.remove("visible");
    } else if (st === "failed" || st === "closed") {
      stopWebRTC(false);
      if (state.videoEnabled && !state.videoPaused) {
        dom.streamCanvas.style.display = "block";
        startFrameLoop(false);
        scheduleWebRTCRetry(3500);
      }
    }
  };

  try {
    pc.addTransceiver("video", { direction: "recvonly" });
    const offer = await pc.createOffer();
    if (gen !== webrtcGen || !state.videoEnabled) {
      pc.close();
      return;
    }
    await pc.setLocalDescription(offer);
    await waitForIceComplete(pc, 2000);
    if (gen !== webrtcGen || !state.videoEnabled) {
      pc.close();
      return;
    }

    const res = await fetch("/api/webrtc/offer", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ sdp: pc.localDescription.sdp, type: pc.localDescription.type }),
    });
    if (gen !== webrtcGen || !state.videoEnabled) {
      pc.close();
      return;
    }
    if (res.status === 503) {
      // Server does not have aiortc installed — use /frame.jpg permanently for this session.
      webrtcSupported = false;
      stopWebRTC(true);
      return;
    }
    if (res.status === 204 || !res.ok) {
      throw new Error("offer HTTP " + res.status);
    }
    const answer = await res.json();
    if (gen !== webrtcGen || !state.videoEnabled) {
      pc.close();
      return;
    }
    await pc.setRemoteDescription(answer);
  } catch {
    if (gen !== webrtcGen) return;
    stopWebRTC(false);
    if (state.videoEnabled) {
      dom.streamCanvas.style.display = "block";
      startFrameLoop(false);
      scheduleWebRTCRetry(6000);
    }
  }
}

export function setVideoPaused(paused) {
  const next = Boolean(paused);
  if (next === state.videoPaused) return;
  state.videoPaused = next;
  dom.btnPause.textContent = state.videoPaused ? "Resume" : "Pause";
  dom.btnPause.classList.toggle("is-active", state.videoPaused);
  dom.btnPause.setAttribute("aria-pressed", state.videoPaused ? "true" : "false");
  if (state.videoPaused) {
    if (state.videoEnabled) {
      if (webrtcActive) {
        if (dom.webrtcVideo.videoWidth > 0 && dom.webrtcVideo.videoHeight > 0) {
          drawVideoSource(dom.webrtcVideo, dom.webrtcVideo.videoWidth, dom.webrtcVideo.videoHeight);
        }
        dom.webrtcVideo.pause();
        dom.webrtcVideo.style.display = "none";
        dom.streamCanvas.style.display = "block";
      }
      stopFrameLoop();
    }
    return;
  }
  if (state.videoEnabled) {
    if (webrtcActive) {
      dom.streamCanvas.style.display = "none";
      dom.traceCanvas.style.display = "none";
      dom.webrtcVideo.style.display = "block";
      webrtcLastVideoTime = dom.webrtcVideo.currentTime || 0;
      webrtcLastFrameTs = Date.now();
      dom.webrtcVideo.play().catch(() => {});
    } else {
      dom.streamCanvas.style.display = "block";
      startFrameLoop(true);
      startWebRTC();
    }
  } else {
    scheduleTraceDraw();
  }
}

export function applyVideoMode(enabled) {
  const next = Boolean(enabled);
  state.videoEnabled = next;
  if (state.videoEnabled) {
    dom.traceCanvas.style.display = "none";
    if (!webrtcActive || state.videoPaused) {
      dom.streamCanvas.style.display = "block";
      if (!state.videoPaused) startFrameLoop(false);
    }
    if (!state.videoPaused) startWebRTC();
  } else {
    stopWebRTC(true);
    stopFrameLoop();
    dom.streamCanvas.style.display = "none";
    dom.traceCanvas.style.display = "block";
    if (!state.videoPaused) scheduleTraceDraw();
  }
}

function drawTraceFrame() {
  traceRafId = null;
  const { traceCtx, trailCanvas, inputs } = dom;
  traceCtx.drawImage(trailCanvas, 0, 0);
  if (!Array.isArray(latestTargets) || latestTargets.length === 0) return;

  const showSymbol = inputs.show_target_symbol.checked;
  const showLabels = inputs.show_labels.checked;
  if (showLabels) traceCtx.font = "11px monospace";

  for (const t of latestTargets) {
    const col = t.color || "#6ef05f";
    if (showSymbol) {
      const r = Math.max(2, (t.diameter || 2) * 0.5);
      traceCtx.strokeStyle = col;
      traceCtx.lineWidth = 1;
      traceCtx.beginPath();
      traceCtx.arc(t.x, t.y, r, 0, Math.PI * 2);
      traceCtx.stroke();
      traceCtx.beginPath();
      traceCtx.moveTo(t.x - r - 3, t.y);
      traceCtx.lineTo(t.x + r + 3, t.y);
      traceCtx.moveTo(t.x, t.y - r - 3);
      traceCtx.lineTo(t.x, t.y + r + 3);
      traceCtx.stroke();
      if (showLabels) {
        traceCtx.fillStyle = col;
        traceCtx.fillText("#" + t.id, t.x + r + 4, t.y - 2);
      }
    } else {
      const px = Math.round(t.x);
      const py = Math.round(t.y);
      traceCtx.fillStyle = col;
      traceCtx.fillRect(px, py, 1, 1);
      if (showLabels) {
        traceCtx.fillText("#" + t.id, px + 3, py - 2);
      }
    }
  }
}

export function scheduleTraceDraw() {
  if (traceRafId !== null) return;
  traceRafId = requestAnimationFrame(drawTraceFrame);
}

export function renderTraceOnly(s) {
  ensureCanvasSize(s.frame_width, s.frame_height);
  if (s.cleared) clearTraceCanvas();

  const { inputs, trailCtx } = dom;
  const width = Math.max(1, Number(inputs.trace_width.value || 1));
  if (Array.isArray(s.seg) && s.seg.length > 0 && inputs.show_trace.checked) {
    trailCtx.lineWidth = width;
    trailCtx.lineCap = width === 1 ? "butt" : "round";
    for (const seg of s.seg) {
      if (width === 1) {
        const x0 = Math.round(seg[2]);
        const y0 = Math.round(seg[3]);
        const x1 = Math.round(seg[4]);
        const y1 = Math.round(seg[5]);
        trailCtx.fillStyle = seg[1];
        if (x0 === x1 && y0 === y1) {
          trailCtx.fillRect(x0, y0, 1, 1);
        } else {
          trailCtx.strokeStyle = seg[1];
          trailCtx.beginPath();
          trailCtx.moveTo(x0 + 0.5, y0 + 0.5);
          trailCtx.lineTo(x1 + 0.5, y1 + 0.5);
          trailCtx.stroke();
        }
      } else {
        trailCtx.strokeStyle = seg[1];
        trailCtx.beginPath();
        trailCtx.moveTo(seg[2], seg[3]);
        trailCtx.lineTo(seg[4], seg[5]);
        trailCtx.stroke();
      }
    }
  }

  if (Array.isArray(s.targets)) {
    latestTargets = s.targets;
  }
  scheduleTraceDraw();
}

export function initStreamWatchdog() {
  // Watchdog: recover stalled WebRTC video OR stalled HTTP /frame.jpg fallback automatically.
  setInterval(() => {
    if (!state.videoEnabled || state.videoPaused) return;
    if (webrtcActive) {
      const curTime = dom.webrtcVideo.currentTime || 0;
      if (curTime > webrtcLastVideoTime) {
        webrtcLastVideoTime = curTime;
        webrtcLastFrameTs = Date.now();
      } else if (Date.now() - webrtcLastFrameTs > 3500) {
        stopWebRTC(false);
        dom.streamCanvas.style.display = "block";
        startFrameLoop(true);
        scheduleWebRTCRetry(2500);
      }
      return;
    }
    if (!frameLoopActive || Date.now() - lastFrameAttemptTs > 4500) {
      startFrameLoop(true);
    }
  }, 1500);

  document.addEventListener("visibilitychange", () => {
    if (!document.hidden && state.videoEnabled && !state.videoPaused) {
      if (webrtcActive) {
        dom.webrtcVideo.play().catch(() => {});
      } else {
        if (Date.now() - lastFrameAttemptTs > 2000) startFrameLoop(true);
        startWebRTC();
      }
    }
  });
}
