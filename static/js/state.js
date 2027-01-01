export const el = (id) => document.getElementById(id);

const webrtcVideo = el("webrtc-video");
const streamCanvas = el("stream-canvas");
const streamCtx = streamCanvas.getContext("2d", { alpha: false });
streamCtx.imageSmoothingEnabled = false;

const traceCanvas = el("trace-canvas");
const traceCtx = traceCanvas.getContext("2d");
traceCtx.imageSmoothingEnabled = false;

const trailCanvas = document.createElement("canvas");
trailCanvas.width = traceCanvas.width;
trailCanvas.height = traceCanvas.height;
const trailCtx = trailCanvas.getContext("2d");
trailCtx.imageSmoothingEnabled = false;

const gridCanvas = el("grid-canvas");
const gridCtx = gridCanvas ? gridCanvas.getContext("2d") : null;

const drawCanvas = el("draw-canvas");
const drawCtx = drawCanvas.getContext("2d");

export const dom = {
  webrtcVideo,
  streamCanvas,
  streamCtx,
  traceCanvas,
  traceCtx,
  trailCanvas,
  trailCtx,
  gridCanvas,
  gridCtx,
  drawCanvas,
  drawCtx,
  streamFallback: el("stream-fallback"),
  stateText: el("state-text"),
  btnPause: el("btn-pause"),
  btnSave: el("btn-save"),
  btnClear: el("btn-clear"),
  btnRefocus: el("btn-refocus"),
  btnFocusLock: el("btn-focus-lock"),
  btnZoomReset: el("btn-zoom-reset"),
  inputDrawColor: el("c-draw-color"),
  inputDrawWidth: el("c-draw-width"),
  btnClearDraw: el("btn-clear-draw"),
  metrics: {
    active: el("m-active"),
    total: el("m-total"),
    fps: el("m-fps"),
    cv: el("m-cv"),
    trace: el("m-trace"),
    scale: el("m-scale"),
    precision: el("m-precision"),
    focusWrap: el("metric-focus"),
    focus: el("m-focus"),
    cam: el("m-cam"),
  },
  inputs: {
    zoom: el("c-zoom"),
    pan_x: el("c-pan-x"),
    pan_y: el("c-pan-y"),
    polarity: el("c-polarity"),
    thresh_mode: el("c-thresh-mode"),
    adaptive_c: el("c-adaptive-c"),
    fixed_threshold: el("c-fixed-thresh"),
    blur_ksize: el("c-blur"),
    morph_order: el("c-morph-order"),
    morph_kernel: el("c-morph-kernel"),
    erode_iters: el("c-erode"),
    dilate_iters: el("c-dilate"),
    min_diameter: el("c-min-d"),
    max_diameter: el("c-max-d"),
    target_diameter_mm: el("c-target-mm"),
    min_circularity: el("c-circ"),
    min_contrast: el("c-min-contrast"),
    detect_scale: el("c-scale"),
    max_targets: el("c-max-targets"),
    min_confirm_frames: el("c-min-confirm"),
    max_miss_frames: el("c-max-miss"),
    max_jump_px: el("c-max-jump"),
    trace_width: el("c-trace-width"),
    trace_min_step_px: el("c-trace-step"),
    kalman_enabled: el("c-kalman"),
    motion_filter_mode: el("c-mf-mode"),
    motion_filter_low_hz: el("c-mf-low"),
    motion_filter_high_hz: el("c-mf-high"),
    shape_filter: el("c-shape"),
    show_trace: el("c-show-trace"),
    show_target_symbol: el("c-show-target-symbol"),
    show_labels: el("c-show-labels"),
    fps: el("c-fps"),
    video_enabled: el("c-video-enabled"),
    view_mode: el("c-view-mode"),
    stream_fps: el("c-stream-fps"),
    jpeg_quality: el("c-jpeg-quality"),
    af_mode: el("c-af-mode"),
    lens_position: el("c-lens"),
  },
  wrapAdaptive: el("wrap-adaptive"),
  wrapFixed: el("wrap-fixed"),
  wrapMfLow: el("wrap-mf-low"),
  wrapMfHigh: el("wrap-mf-high"),
  wrapLens: el("wrap-lens"),
  valZoom: el("v-zoom"),
  valPanX: el("v-pan-x"),
  valPanY: el("v-pan-y"),
  valAdaptive: el("v-adaptive-c"),
  valFixed: el("v-fixed-thresh"),
  valCirc: el("v-circ"),
  valJpeg: el("v-jpeg"),
  valLens: el("v-lens"),
  sourceModeSel: el("c-source-mode"),
  wrapRec: el("wrap-rec"),
  btnRec: el("btn-rec"),
  recStatus: el("rec-status"),
  wrapFile: el("wrap-file"),
  videoSelect: el("c-video-select"),
  btnAnalyze: el("btn-analyze"),
  btnSrcDl: el("btn-src-dl"),
  btnSrcDel: el("btn-src-del"),
  analyzeStatus: el("analyze-status"),
  analyzeBar: el("analyze-bar"),
  fileUpload: el("file-upload"),
  btnUpload: el("btn-upload"),
  uploadStatus: el("upload-status"),
  resultSelect: el("c-result-select"),
  btnResDl: el("btn-res-dl"),
  btnResDel: el("btn-res-del"),
  configSelect: el("c-config-select"),
  configNameInput: el("c-config-name"),
  btnCfgAdd: el("btn-cfg-add"),
  btnCfgDel: el("btn-cfg-del"),
  videoStage: document.querySelector(".video"),
  levelsLayer: el("levels-layer"),
  railTop: el("rail-top"),
  railBottom: el("rail-bottom"),
  railLeft: el("rail-left"),
  railRight: el("rail-right"),
  btnAddXBar: el("btn-add-x-bar"),
  btnAddYBar: el("btn-add-y-bar"),
  gridTypeSelect: el("c-grid-type"),
};

export const state = {
  focusLocked: false,
  videoEnabled: true,
  videoPaused: false,
  sourceMode: "live",
  isRecording: false,
  lastRecFile: null,
  isAnalyzing: false,
  lastResultFile: null,
  activeConfigName: "",
};

export async function postJSON(url, body) {
  try {
    const res = await fetch(url, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: body ? JSON.stringify(body) : "{}",
    });
    if (!res.ok) return null;
    return await res.json();
  } catch {
    return null;
  }
}

export function formatSize(bytes) {
  const n = Number(bytes || 0);
  if (n >= 1024 * 1024) return (n / (1024 * 1024)).toFixed(1) + "M";
  if (n >= 1024) return Math.round(n / 1024) + "K";
  return n + "B";
}

export function formatLens(d) {
  const val = Number(d ?? 0);
  if (val < 0.05) return val.toFixed(1) + " D (inf)";
  return val.toFixed(1) + " D (~" + Math.round(100 / val) + " cm)";
}
