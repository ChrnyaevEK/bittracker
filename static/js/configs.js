import { dom, formatLens, postJSON, state } from "./state.js";
import { applyVideoMode } from "./stream.js";

export function syncFocusLockButton(locked) {
  state.focusLocked = Boolean(locked);
  dom.btnFocusLock.textContent = state.focusLocked ? "Unlock AF" : "Lock Focus";
}

export function syncThreshVisibility() {
  const isFixed = dom.inputs.thresh_mode.value === "fixed";
  dom.wrapAdaptive.style.display = isFixed ? "none" : "flex";
  dom.wrapFixed.style.display = isFixed ? "flex" : "none";
}

export function syncMotionFilterVisibility() {
  const m = dom.inputs.motion_filter_mode.value;
  dom.wrapMfLow.style.display = m === "highpass" || m === "bandpass" ? "flex" : "none";
  dom.wrapMfHigh.style.display = m === "lowpass" || m === "bandpass" ? "flex" : "none";
}

export function syncFocusVisibility() {
  const isManual = dom.inputs.af_mode.value === "manual";
  dom.wrapLens.style.display = isManual ? "flex" : "none";
  syncFocusLockButton(isManual);
}

export function syncZoomControls() {
  const z = Number(dom.inputs.zoom.value || 1);
  const canPan = z > 1.01;
  dom.valZoom.textContent = z.toFixed(2) + "x";
  dom.valPanX.textContent = Math.round(Number(dom.inputs.pan_x.value)) + "%";
  dom.valPanY.textContent = Math.round(Number(dom.inputs.pan_y.value)) + "%";
  dom.inputs.pan_x.disabled = !canPan;
  dom.inputs.pan_y.disabled = !canPan;
}

export function applyConfigToUI(cfg) {
  if (!cfg) return;
  const { inputs } = dom;
  inputs.zoom.value = cfg.zoom ?? 1;
  inputs.pan_x.value = Math.round((cfg.pan_x ?? 0.5) * 100);
  inputs.pan_y.value = Math.round((cfg.pan_y ?? 0.5) * 100);
  syncZoomControls();

  inputs.polarity.value = cfg.polarity;
  inputs.thresh_mode.value = cfg.thresh_mode;
  inputs.adaptive_c.value = cfg.adaptive_c;
  dom.valAdaptive.textContent = String(cfg.adaptive_c);
  inputs.fixed_threshold.value = cfg.fixed_threshold;
  dom.valFixed.textContent = String(cfg.fixed_threshold);
  inputs.blur_ksize.value = String(cfg.blur_ksize ?? 3);
  inputs.morph_order.value = cfg.morph_order === "dilate_erode" ? "dilate_erode" : "erode_dilate";
  inputs.morph_kernel.value = String(cfg.morph_kernel ?? 3);
  inputs.erode_iters.value = cfg.erode_iters ?? 0;
  inputs.dilate_iters.value = cfg.dilate_iters ?? 0;
  inputs.min_diameter.value = cfg.min_diameter;
  inputs.max_diameter.value = cfg.max_diameter;
  inputs.target_diameter_mm.value = cfg.target_diameter_mm ?? 0;
  inputs.min_circularity.value = cfg.min_circularity;
  dom.valCirc.textContent = Number(cfg.min_circularity).toFixed(2);
  inputs.min_contrast.value = cfg.min_contrast ?? 12;
  inputs.detect_scale.value = String(cfg.detect_scale);
  inputs.max_targets.value = cfg.max_targets;
  inputs.min_confirm_frames.value = cfg.min_confirm_frames ?? 2;
  inputs.max_miss_frames.value = cfg.max_miss_frames ?? 6;
  inputs.max_jump_px.value = cfg.max_jump_px;
  inputs.trace_width.value = cfg.trace_width ?? 2;
  inputs.trace_min_step_px.value = cfg.trace_min_step_px ?? 0.75;
  inputs.kalman_enabled.checked = cfg.kalman_enabled !== false;
  inputs.motion_filter_mode.value = cfg.motion_filter_mode || "off";
  inputs.motion_filter_low_hz.value = cfg.motion_filter_low_hz ?? 0.5;
  inputs.motion_filter_high_hz.value = cfg.motion_filter_high_hz ?? 5.0;
  inputs.shape_filter.checked = cfg.shape_filter !== false;
  inputs.show_trace.checked = Boolean(cfg.show_trace);
  inputs.show_target_symbol.checked = cfg.show_target_symbol !== false;
  inputs.show_labels.checked = Boolean(cfg.show_labels);
  inputs.fps.value = cfg.fps ?? 30;
  inputs.video_enabled.checked = cfg.video_enabled !== false;
  inputs.view_mode.value = cfg.view_mode === "processed" ? "processed" : "raw";
  applyVideoMode(inputs.video_enabled.checked);
  inputs.stream_fps.value = cfg.stream_fps ?? 20;
  inputs.jpeg_quality.value = cfg.jpeg_quality ?? 75;
  dom.valJpeg.textContent = String(cfg.jpeg_quality ?? 75);
  inputs.af_mode.value = cfg.af_mode || "continuous";
  inputs.lens_position.value = cfg.lens_position ?? 0;
  dom.valLens.textContent = formatLens(cfg.lens_position ?? 0);
  syncThreshVisibility();
  syncMotionFilterVisibility();
  syncFocusVisibility();
}

export async function patchConfig(patch) {
  const updated = await postJSON("/api/config", patch);
  if (updated) applyConfigToUI(updated);
}

export async function loadConfig() {
  try {
    const res = await fetch("/api/config", { cache: "no-store" });
    if (res.ok) applyConfigToUI(await res.json());
  } catch {
    // ignore transient offline error
  }
}

const DEFAULT_PROFILE = "default";

function isDefaultProfile(name) {
  return String(name || "").trim().toLowerCase() === DEFAULT_PROFILE;
}

export function renderConfigProfiles(profiles, active) {
  const { configSelect, btnCfgDel } = dom;
  const list = Array.isArray(profiles) && profiles.length > 0 ? profiles : [DEFAULT_PROFILE];
  state.activeConfigName = active && list.includes(active) ? active : list[0];
  configSelect.innerHTML = "";
  for (const name of list) {
    const opt = document.createElement("option");
    opt.value = name;
    opt.textContent = name;
    if (name === state.activeConfigName) opt.selected = true;
    configSelect.appendChild(opt);
  }
  btnCfgDel.disabled = isDefaultProfile(state.activeConfigName);
}

export async function loadConfigs() {
  try {
    const res = await fetch("/api/configs", { cache: "no-store" });
    if (!res.ok) return;
    const data = await res.json();
    renderConfigProfiles(data.profiles || [], data.active || DEFAULT_PROFILE);
  } catch {
    // ignore transient offline error
  }
}

export async function saveActiveConfig() {
  const target = dom.configSelect.value || state.activeConfigName || DEFAULT_PROFILE;
  const res = await postJSON("/api/configs/save", { name: target });
  if (res && res.ok) {
    renderConfigProfiles(res.profiles || [], res.active || target);
    return true;
  }
  return false;
}

async function createProfile() {
  const name = (dom.configNameInput.value || "").trim();
  if (!name) return;
  const res = await postJSON("/api/configs/save", { name });
  if (res && res.ok) {
    dom.configNameInput.value = "";
    renderConfigProfiles(res.profiles || [], res.active || name);
  }
}

export function initConfigs() {
  const { configSelect, configNameInput, btnCfgAdd, btnCfgDel } = dom;

  configSelect.addEventListener("change", async () => {
    const name = configSelect.value;
    btnCfgDel.disabled = !name || isDefaultProfile(name);
    if (!name) return;
    const res = await postJSON("/api/configs/select", { name });
    if (res && res.ok) {
      renderConfigProfiles(res.profiles || [], res.active || name);
      if (res.config) applyConfigToUI(res.config);
    }
  });

  btnCfgAdd.addEventListener("click", createProfile);
  configNameInput.addEventListener("keydown", (ev) => {
    if (ev.key === "Enter") {
      ev.preventDefault();
      createProfile();
    }
  });

  btnCfgDel.addEventListener("click", async () => {
    const name = configSelect.value;
    if (!name || isDefaultProfile(name)) return;
    const res = await postJSON("/api/configs/delete", { name });
    if (res) {
      renderConfigProfiles(res.profiles || [], res.active || DEFAULT_PROFILE);
      if (res.config) applyConfigToUI(res.config);
    }
  });
}
