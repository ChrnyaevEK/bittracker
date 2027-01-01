import { dom, formatLens, postJSON, state } from "./state.js";
import { initDraw } from "./draw.js";
import { initLevelBars } from "./levels.js";
import { initGrid } from "./grid.js";
import {
  applyVideoMode,
  clearTraceCanvas,
  initStreamWatchdog,
  renderTraceOnly,
  scheduleTraceDraw,
  setVideoPaused,
  startFrameLoop,
  startWebRTC,
  stopFrameLoop,
  stopWebRTC,
} from "./stream.js";
import { initFiles, loadVideos, syncSourceModeUI } from "./files.js";
import {
  applyConfigToUI,
  initConfigs,
  loadConfig,
  loadConfigs,
  patchConfig,
  saveActiveConfig,
  syncFocusLockButton,
  syncFocusVisibility,
  syncMotionFilterVisibility,
  syncThreshVisibility,
  syncZoomControls,
} from "./configs.js";

let sseSource = null;
let lastSseTs = 0;
let saveTimer = null;

function setStateText(text) {
  dom.stateText.textContent = text;
  const up = String(text || "").toUpperCase();
  if (up.includes("ERR") || up.includes("FAIL")) {
    dom.stateText.dataset.tone = "danger";
  } else if (up.includes("TRACK") || up.includes("RUN") || up.includes("ANALYZ")) {
    dom.stateText.dataset.tone = "ok";
  } else if (up.includes("NO CAMERA") || up.includes("RECONNECT") || up.includes("OFFLINE") || up.includes("PAUSE")) {
    dom.stateText.dataset.tone = "warn";
  } else {
    dom.stateText.dataset.tone = "";
  }
}

function renderStatus(s) {
  if (!s || !s.state) return;
  const { metrics, inputs } = dom;
  setStateText(s.state);
  metrics.active.textContent = String(s.active_count ?? 0);
  metrics.total.textContent = String(s.total_tracks ?? 0);
  metrics.fps.textContent = s.fps !== undefined ? s.fps.toFixed(1) : "--";
  metrics.cv.textContent = s.process_ms !== undefined ? s.process_ms.toFixed(2) + " ms" : "-- ms";
  metrics.trace.textContent = String(s.trace_count ?? 0);
  metrics.scale.textContent =
    s.mm_per_px !== null && s.mm_per_px !== undefined
      ? Number(s.mm_per_px).toFixed(3) + " mm/px"
      : "-- mm/px";
  metrics.precision.textContent =
    s.precision_mm !== null && s.precision_mm !== undefined
      ? "\u00b1" + Number(s.precision_mm).toFixed(3) + " mm"
      : "-- mm";
  if (s.frame_width) {
    const tag = s.zoom > 1.01 ? " (ISP)" : "";
    metrics.cam.textContent = s.frame_width + "x" + s.frame_height + tag;
  } else {
    metrics.cam.textContent = "--";
  }

  if (s.has_autofocus) {
    metrics.focusWrap.style.display = "inline-flex";
    const suffix = s.focus_locked ? " [LOCKED]" : "";
    metrics.focus.textContent =
      s.lens_position !== null && s.lens_position !== undefined
        ? formatLens(s.lens_position) + suffix
        : s.focus_locked
          ? "LOCKED"
          : "AUTO";
    if (s.focus_locked !== undefined) syncFocusLockButton(s.focus_locked);
  } else {
    metrics.focusWrap.style.display = "none";
  }

  if (s.video_enabled !== undefined && Boolean(s.video_enabled) !== state.videoEnabled) {
    inputs.video_enabled.checked = Boolean(s.video_enabled);
    applyVideoMode(s.video_enabled);
  }
  if (
    s.source_mode !== undefined &&
    s.source_mode !== state.sourceMode &&
    document.activeElement !== dom.sourceModeSel
  ) {
    syncSourceModeUI(s.source_mode);
  }
  if (s.recording !== undefined) {
    const nextRec = Boolean(s.recording);
    if (state.isRecording && !nextRec && state.lastRecFile) {
      loadVideos(state.lastRecFile, null);
    }
    state.isRecording = nextRec;
    if (nextRec && s.rec_file) state.lastRecFile = s.rec_file;
    dom.btnRec.textContent = nextRec ? "Stop Rec" : "Record";
    dom.btnRec.classList.toggle("is-recording", nextRec);
    dom.btnRec.setAttribute("aria-pressed", nextRec ? "true" : "false");
    dom.recStatus.classList.toggle("is-recording", nextRec);
    const canRec = state.sourceMode === "live" || state.sourceMode === "sim";
    dom.btnRec.disabled = !canRec && !nextRec;
    dom.recStatus.textContent = nextRec
      ? "REC " + String(s.rec_frames ?? 0) + "f"
      : canRec
        ? "idle"
        : "file mode";
  }
  if (s.analysis) {
    const a = s.analysis;
    const nextRun = Boolean(a.running);
    if (state.isAnalyzing && !nextRun && a.result_video) {
      state.lastResultFile = a.result_video;
      loadVideos(null, a.result_video);
    }
    state.isAnalyzing = nextRun;
    dom.btnAnalyze.textContent = nextRun ? "Stop" : "Run";
    const pct = Math.max(0, Math.min(100, Number(a.percent || 0)));
    if (nextRun) {
      const totalTxt =
        a.total > 0 ? " (" + a.frame + "/" + a.total + ")" : " (" + a.frame + "f)";
      dom.analyzeStatus.textContent = pct.toFixed(0) + "%" + totalTxt;
      if (dom.analyzeBar) dom.analyzeBar.style.width = pct.toFixed(1) + "%";
    } else if (a.error) {
      dom.analyzeStatus.textContent = "err: " + String(a.error).slice(0, 22);
      if (dom.analyzeBar) dom.analyzeBar.style.width = "0%";
    } else if (a.done && a.result_video) {
      dom.analyzeStatus.textContent = "done";
      if (dom.analyzeBar) dom.analyzeBar.style.width = "100%";
    } else {
      dom.analyzeStatus.textContent = "idle";
      if (dom.analyzeBar) dom.analyzeBar.style.width = "0%";
    }
  }
  if (!state.videoEnabled && !state.videoPaused) renderTraceOnly(s);
}

function bindControls() {
  const { inputs } = dom;

  dom.btnPause.addEventListener("click", () => {
    setVideoPaused(!state.videoPaused);
  });

  dom.btnSave.addEventListener("click", async () => {
    const ok = await saveActiveConfig();
    dom.btnSave.textContent = ok ? "Saved" : "Error";
    if (saveTimer) clearTimeout(saveTimer);
    saveTimer = setTimeout(() => {
      dom.btnSave.textContent = "Save";
    }, 1500);
  });

  dom.btnClear.addEventListener("click", () => {
    clearTraceCanvas();
    postJSON("/api/clear-trace", { reset_tracks: true });
  });

  inputs.zoom.addEventListener("input", syncZoomControls);
  inputs.zoom.addEventListener("change", () => patchConfig({ zoom: Number(inputs.zoom.value) }));
  inputs.pan_x.addEventListener("input", syncZoomControls);
  inputs.pan_x.addEventListener("change", () =>
    patchConfig({ pan_x: Number(inputs.pan_x.value) / 100 })
  );
  inputs.pan_y.addEventListener("input", syncZoomControls);
  inputs.pan_y.addEventListener("change", () =>
    patchConfig({ pan_y: Number(inputs.pan_y.value) / 100 })
  );
  dom.btnZoomReset.addEventListener("click", () =>
    patchConfig({ zoom: 1.0, pan_x: 0.5, pan_y: 0.5 })
  );

  inputs.polarity.addEventListener("change", () => patchConfig({ polarity: inputs.polarity.value }));
  inputs.thresh_mode.addEventListener("change", () => {
    syncThreshVisibility();
    patchConfig({ thresh_mode: inputs.thresh_mode.value });
  });
  inputs.adaptive_c.addEventListener("input", () => {
    dom.valAdaptive.textContent = inputs.adaptive_c.value;
  });
  inputs.adaptive_c.addEventListener("change", () =>
    patchConfig({ adaptive_c: Number(inputs.adaptive_c.value) })
  );
  inputs.fixed_threshold.addEventListener("input", () => {
    dom.valFixed.textContent = inputs.fixed_threshold.value;
  });
  inputs.fixed_threshold.addEventListener("change", () =>
    patchConfig({ fixed_threshold: Number(inputs.fixed_threshold.value) })
  );
  inputs.blur_ksize.addEventListener("change", () =>
    patchConfig({ blur_ksize: Number(inputs.blur_ksize.value) })
  );
  inputs.morph_order.addEventListener("change", () =>
    patchConfig({ morph_order: inputs.morph_order.value })
  );
  inputs.morph_kernel.addEventListener("change", () =>
    patchConfig({ morph_kernel: Number(inputs.morph_kernel.value) })
  );
  inputs.erode_iters.addEventListener("change", () =>
    patchConfig({ erode_iters: Number(inputs.erode_iters.value) })
  );
  inputs.dilate_iters.addEventListener("change", () =>
    patchConfig({ dilate_iters: Number(inputs.dilate_iters.value) })
  );
  inputs.min_diameter.addEventListener("change", () =>
    patchConfig({ min_diameter: Number(inputs.min_diameter.value) })
  );
  inputs.max_diameter.addEventListener("change", () =>
    patchConfig({ max_diameter: Number(inputs.max_diameter.value) })
  );
  inputs.target_diameter_mm.addEventListener("change", () =>
    patchConfig({ target_diameter_mm: Number(inputs.target_diameter_mm.value) })
  );
  inputs.min_circularity.addEventListener("input", () => {
    dom.valCirc.textContent = Number(inputs.min_circularity.value).toFixed(2);
  });
  inputs.min_circularity.addEventListener("change", () =>
    patchConfig({ min_circularity: Number(inputs.min_circularity.value) })
  );
  inputs.min_contrast.addEventListener("change", () =>
    patchConfig({ min_contrast: Number(inputs.min_contrast.value) })
  );
  inputs.detect_scale.addEventListener("change", () =>
    patchConfig({ detect_scale: Number(inputs.detect_scale.value) })
  );
  inputs.max_targets.addEventListener("change", () =>
    patchConfig({ max_targets: Number(inputs.max_targets.value) })
  );
  inputs.min_confirm_frames.addEventListener("change", () =>
    patchConfig({ min_confirm_frames: Number(inputs.min_confirm_frames.value) })
  );
  inputs.max_miss_frames.addEventListener("change", () =>
    patchConfig({ max_miss_frames: Number(inputs.max_miss_frames.value) })
  );
  inputs.max_jump_px.addEventListener("change", () =>
    patchConfig({ max_jump_px: Number(inputs.max_jump_px.value) })
  );
  inputs.trace_width.addEventListener("change", () =>
    patchConfig({ trace_width: Number(inputs.trace_width.value) })
  );
  inputs.trace_min_step_px.addEventListener("change", () =>
    patchConfig({ trace_min_step_px: Number(inputs.trace_min_step_px.value) })
  );
  inputs.kalman_enabled.addEventListener("change", () =>
    patchConfig({ kalman_enabled: inputs.kalman_enabled.checked })
  );
  inputs.motion_filter_mode.addEventListener("change", () => {
    syncMotionFilterVisibility();
    patchConfig({ motion_filter_mode: inputs.motion_filter_mode.value });
  });
  inputs.motion_filter_low_hz.addEventListener("change", () =>
    patchConfig({ motion_filter_low_hz: Number(inputs.motion_filter_low_hz.value) })
  );
  inputs.motion_filter_high_hz.addEventListener("change", () =>
    patchConfig({ motion_filter_high_hz: Number(inputs.motion_filter_high_hz.value) })
  );
  inputs.shape_filter.addEventListener("change", () =>
    patchConfig({ shape_filter: inputs.shape_filter.checked })
  );
  inputs.show_trace.addEventListener("change", () =>
    patchConfig({ show_trace: inputs.show_trace.checked })
  );
  inputs.show_target_symbol.addEventListener("change", () => {
    if (!state.videoEnabled) scheduleTraceDraw();
    patchConfig({ show_target_symbol: inputs.show_target_symbol.checked });
  });
  inputs.show_labels.addEventListener("change", () => {
    if (!state.videoEnabled) scheduleTraceDraw();
    patchConfig({ show_labels: inputs.show_labels.checked });
  });
  inputs.fps.addEventListener("change", () => patchConfig({ fps: Number(inputs.fps.value) }));
  inputs.video_enabled.addEventListener("change", () => {
    applyVideoMode(inputs.video_enabled.checked);
    patchConfig({ video_enabled: inputs.video_enabled.checked });
  });
  inputs.view_mode.addEventListener("change", () =>
    patchConfig({ view_mode: inputs.view_mode.value })
  );
  inputs.stream_fps.addEventListener("change", () =>
    patchConfig({ stream_fps: Number(inputs.stream_fps.value) })
  );
  inputs.jpeg_quality.addEventListener("input", () => {
    dom.valJpeg.textContent = inputs.jpeg_quality.value;
  });
  inputs.jpeg_quality.addEventListener("change", () =>
    patchConfig({ jpeg_quality: Number(inputs.jpeg_quality.value) })
  );
  inputs.af_mode.addEventListener("change", () => {
    syncFocusVisibility();
    patchConfig({ af_mode: inputs.af_mode.value });
  });
  inputs.lens_position.addEventListener("input", () => {
    dom.valLens.textContent = formatLens(inputs.lens_position.value);
  });
  inputs.lens_position.addEventListener("change", () =>
    patchConfig({ af_mode: "manual", lens_position: Number(inputs.lens_position.value) })
  );

  dom.btnRefocus.addEventListener("click", async () => {
    const res = await postJSON("/api/autofocus");
    if (res && res.config) applyConfigToUI(res.config);
  });

  dom.btnFocusLock.addEventListener("click", async () => {
    const res = await postJSON("/api/focus-lock", { locked: !state.focusLocked });
    if (res && res.config) applyConfigToUI(res.config);
  });
}

function initTabs() {
  const buttons = Array.from(document.querySelectorAll(".tab-btn"));
  const panes = Array.from(document.querySelectorAll(".tab-pane"));
  const valid = new Set(buttons.map((b) => b.dataset.tab));

  function activate(tabName, save) {
    const next = valid.has(tabName) ? tabName : "source";
    for (const btn of buttons) {
      const active = btn.dataset.tab === next;
      btn.classList.toggle("is-active", active);
      btn.setAttribute("aria-selected", active ? "true" : "false");
    }
    for (const pane of panes) {
      pane.classList.toggle("hidden", pane.dataset.pane !== next);
    }
    if (save) {
      try {
        localStorage.setItem("bittracker.activeTab", next);
      } catch {
        // ignore storage errors in restricted contexts
      }
    }
  }

  for (const btn of buttons) {
    btn.addEventListener("click", () => activate(btn.dataset.tab, true));
  }

  let savedTab = "source";
  try {
    savedTab = localStorage.getItem("bittracker.activeTab") || "source";
  } catch {
    savedTab = "source";
  }
  activate(savedTab, false);
}

function startPolling() {
  setInterval(async () => {
    try {
      const res = await fetch("/api/status", { cache: "no-store" });
      if (res.ok) renderStatus(await res.json());
    } catch {
      setStateText("OFFLINE");
    }
  }, 250);
}

function connectSSE() {
  if (sseSource) {
    sseSource.close();
    sseSource = null;
  }
  lastSseTs = Date.now();
  sseSource = new EventSource("/api/events");
  sseSource.onmessage = (ev) => {
    lastSseTs = Date.now();
    try {
      renderStatus(JSON.parse(ev.data));
    } catch {
      // ignore malformed packet
    }
  };
  sseSource.onerror = () => {
    setStateText("RECONNECTING");
  };
}

initTabs();
initDraw();
initGrid();
initLevelBars();
initFiles();
initConfigs();
bindControls();
initStreamWatchdog();

document.addEventListener("keydown", (ev) => {
  if (ev.code !== "Space" || ev.metaKey || ev.ctrlKey || ev.altKey) return;
  const tag = ev.target && ev.target.tagName ? ev.target.tagName.toUpperCase() : "";
  if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT" || tag === "BUTTON") return;
  ev.preventDefault();
  setVideoPaused(!state.videoPaused);
});

if (typeof EventSource !== "undefined") {
  connectSSE();
  setInterval(() => {
    if (Date.now() - lastSseTs > 6000) {
      setStateText("RECONNECTING");
      connectSSE();
    }
  }, 3000);
} else {
  startPolling();
}

window.addEventListener("pagehide", () => {
  stopWebRTC(true);
  stopFrameLoop();
  if (sseSource) {
    sseSource.close();
    sseSource = null;
  }
});

Promise.all([loadConfig(), loadConfigs(), loadVideos()]).finally(() => {
  if (state.videoEnabled) {
    dom.streamCanvas.style.display = "block";
    startFrameLoop(false);
    startWebRTC();
  }
});
