"""Runtime configuration and thread-safe parameter container."""

from __future__ import annotations

from dataclasses import asdict, dataclass
import json
import os
from pathlib import Path
import re
import threading
from typing import Any, Optional


VALID_POLARITIES = ("bright", "dark", "auto")
VALID_THRESH_MODES = ("adaptive", "fixed")
VALID_AF_MODES = ("continuous", "auto", "manual")
VALID_VIEW_MODES = ("raw", "processed")
VALID_MORPH_ORDERS = ("erode_dilate", "dilate_erode")
VALID_MOTION_FILTER_MODES = ("off", "lowpass", "highpass", "bandpass")


@dataclass
class TrackerConfig:
    # Server
    host: str = "0.0.0.0"
    port: int = 8080

    # Camera (Raspberry Pi Camera Module 3 / IMX708 via Picamera2)
    width: int = 640
    height: int = 480
    fps: int = 30
    video_enabled: bool = True
    view_mode: str = "raw"  # raw | processed
    stream_fps: int = 20
    jpeg_quality: int = 75
    flip_h: bool = False
    flip_v: bool = False

    # Digital zoom / ROI crop (cuts visible area before CV + JPEG encoding to boost FPS)
    zoom: float = 1.0  # 1.0 (full frame) .. 8.0
    pan_x: float = 0.5  # 0.0 (left) .. 1.0 (right)
    pan_y: float = 0.5  # 0.0 (top) .. 1.0 (bottom)

    # Autofocus (Raspberry Pi Camera Module 3 / IMX708 via Picamera2)
    af_mode: str = "continuous"  # continuous | auto | manual
    lens_position: float = 0.0  # diopters (1 / meters), used when af_mode == "manual"

    # Detection (tuned for ~10x10px circular targets whose size may vary)
    polarity: str = "bright"  # bright | dark | auto
    thresh_mode: str = "adaptive"  # adaptive | fixed
    adaptive_block_size: int = 31  # odd integer, ~3x target diameter
    adaptive_c: int = 18  # contrast offset for adaptive threshold
    fixed_threshold: int = 200  # 0..255 for fixed threshold mode
    blur_ksize: int = 3  # 0 (off), 3, or 5
    morph_kernel: int = 3  # elliptical kernel size: 3, 5, or 7
    morph_order: str = "erode_dilate"  # erode_dilate (open) | dilate_erode (close)
    erode_iters: int = 0  # 0..10 (0 = off)
    dilate_iters: int = 0  # 0..10 (0 = off)
    detect_scale: float = 1.0  # 0.5..1.0 downscale factor for faster full-frame detection

    # Shape & size gates (diameter in full-resolution pixels)
    shape_filter: bool = True  # False disables circularity/aspect/extent/solidity rejection (best for 1-3px dots)
    min_diameter: float = 4.0
    max_diameter: float = 80.0
    target_diameter_mm: float = 0.0  # actual target diameter in mm (0 = disabled)
    min_circularity: float = 0.50
    min_aspect_ratio: float = 0.55
    min_extent: float = 0.42
    min_solidity: float = 0.72
    min_contrast: float = 12.0

    # Multi-target tracking
    kalman_enabled: bool = True  # False disables smoothing filter for raw pixel/sub-pixel tracking
    motion_filter_mode: str = "off"  # off | lowpass | highpass | bandpass
    motion_filter_low_hz: float = 0.5  # high-pass / band-pass lower cutoff frequency (Hz)
    motion_filter_high_hz: float = 5.0  # low-pass / band-pass upper cutoff frequency (Hz)
    max_targets: int = 16
    min_confirm_frames: int = 2  # consecutive hits before confirming a new target & drawing trail
    max_miss_frames: int = 6  # predict briefly through occlusions before closing an active track
    max_jump_px: float = 150.0  # association distance gate around predicted position
    process_noise: float = 140.0  # Kalman acceleration variance
    measurement_noise: float = 1.5  # Kalman measurement variance (px^2)

    # Persistent trail & overlays
    trace_width: int = 2  # line thickness in pixels (1..10; 1 = crisp pixel-level trail)
    trace_min_step_px: float = 0.75  # minimum movement before drawing a new trail segment (0 = every move)
    show_overlay: bool = True
    show_trace: bool = True
    show_target_symbol: bool = True
    show_labels: bool = True

    # Console logging
    log_interval: float = 1.0  # seconds between periodic tracking summaries (0 = disable)
    log_level: str = "INFO"

    def clamped(self) -> "TrackerConfig":
        """Return a normalized copy with safe bounds."""
        c = TrackerConfig(**asdict(self))
        c.port = max(1, min(65535, int(c.port)))
        c.width = max(160, min(1920, int(c.width)))
        c.height = max(120, min(1080, int(c.height)))
        c.fps = max(1, min(120, int(c.fps)))
        c.stream_fps = max(1, min(60, int(c.stream_fps)))
        c.jpeg_quality = max(25, min(95, int(c.jpeg_quality)))
        c.zoom = max(1.0, min(8.0, float(c.zoom)))
        c.pan_x = max(0.0, min(1.0, float(c.pan_x)))
        c.pan_y = max(0.0, min(1.0, float(c.pan_y)))

        if c.polarity not in VALID_POLARITIES:
            c.polarity = "bright"
        if c.thresh_mode not in VALID_THRESH_MODES:
            c.thresh_mode = "adaptive"
        if c.af_mode not in VALID_AF_MODES:
            c.af_mode = "continuous"
        if c.view_mode not in VALID_VIEW_MODES:
            c.view_mode = "raw"
        c.lens_position = max(0.0, min(15.0, float(c.lens_position)))

        block = max(5, min(151, int(c.adaptive_block_size)))
        c.adaptive_block_size = block if block % 2 == 1 else block + 1
        c.adaptive_c = max(1, min(100, int(c.adaptive_c)))
        c.fixed_threshold = max(0, min(255, int(c.fixed_threshold)))
        c.detect_scale = max(0.25, min(1.0, float(c.detect_scale)))

        blur = int(c.blur_ksize)
        if blur <= 1:
            c.blur_ksize = 0
        elif blur <= 3:
            c.blur_ksize = 3
        else:
            c.blur_ksize = 5

        mk = int(c.morph_kernel)
        if mk <= 3:
            c.morph_kernel = 3
        elif mk <= 5:
            c.morph_kernel = 5
        else:
            c.morph_kernel = 7
        if c.morph_order not in VALID_MORPH_ORDERS:
            c.morph_order = "erode_dilate"
        c.erode_iters = max(0, min(10, int(c.erode_iters)))
        c.dilate_iters = max(0, min(10, int(c.dilate_iters)))

        c.min_diameter = max(1.0, min(400.0, float(c.min_diameter)))
        c.max_diameter = max(c.min_diameter + 1.0, min(600.0, float(c.max_diameter)))
        c.target_diameter_mm = max(0.0, min(1000.0, float(c.target_diameter_mm)))
        c.min_circularity = max(0.0, min(0.98, float(c.min_circularity)))
        c.min_aspect_ratio = max(0.0, min(1.0, float(c.min_aspect_ratio)))
        c.min_extent = max(0.0, min(0.95, float(c.min_extent)))
        c.min_solidity = max(0.0, min(1.0, float(c.min_solidity)))
        c.min_contrast = max(0.0, min(200.0, float(c.min_contrast)))

        c.max_targets = max(1, min(64, int(c.max_targets)))
        if c.motion_filter_mode not in VALID_MOTION_FILTER_MODES:
            c.motion_filter_mode = "off"
        c.motion_filter_low_hz = max(0.05, min(60.0, float(c.motion_filter_low_hz)))
        c.motion_filter_high_hz = max(0.05, min(60.0, float(c.motion_filter_high_hz)))
        if c.motion_filter_mode == "bandpass" and c.motion_filter_high_hz <= c.motion_filter_low_hz:
            c.motion_filter_high_hz = min(60.0, c.motion_filter_low_hz + 0.1)
        c.min_confirm_frames = max(1, min(15, int(c.min_confirm_frames)))
        c.max_miss_frames = max(1, min(60, int(c.max_miss_frames)))
        c.max_jump_px = max(10.0, min(1500.0, float(c.max_jump_px)))
        c.process_noise = max(1.0, min(5000.0, float(c.process_noise)))
        c.measurement_noise = max(0.05, min(100.0, float(c.measurement_noise)))

        c.trace_width = max(1, min(10, int(c.trace_width)))
        c.trace_min_step_px = max(0.0, min(20.0, float(c.trace_min_step_px)))
        c.log_interval = max(0.0, min(60.0, float(c.log_interval)))
        return c

    def to_public_dict(self) -> dict[str, Any]:
        """Serialize runtime-tunable settings for the web UI."""
        return asdict(self)


# Keys allowed to be modified live via POST /api/config
LIVE_CONFIG_KEYS = {
    "polarity",
    "thresh_mode",
    "adaptive_block_size",
    "adaptive_c",
    "fixed_threshold",
    "blur_ksize",
    "morph_kernel",
    "morph_order",
    "erode_iters",
    "dilate_iters",
    "detect_scale",
    "min_diameter",
    "max_diameter",
    "target_diameter_mm",
    "shape_filter",
    "min_circularity",
    "min_aspect_ratio",
    "min_extent",
    "min_solidity",
    "min_contrast",
    "kalman_enabled",
    "motion_filter_mode",
    "motion_filter_low_hz",
    "motion_filter_high_hz",
    "max_targets",
    "min_confirm_frames",
    "max_miss_frames",
    "max_jump_px",
    "process_noise",
    "measurement_noise",
    "trace_width",
    "trace_min_step_px",
    "show_overlay",
    "show_trace",
    "show_target_symbol",
    "show_labels",
    "fps",
    "video_enabled",
    "view_mode",
    "stream_fps",
    "jpeg_quality",
    "zoom",
    "pan_x",
    "pan_y",
    "af_mode",
    "lens_position",
}


def compute_output_size(base_w: int, base_h: int, zoom: float) -> tuple[int, int]:
    """Compute even ISP output dimensions (w, h) matching the zoom factor."""
    bw = max(64, int(base_w))
    bh = max(48, int(base_h))
    z = max(1.0, min(8.0, float(zoom)))
    if z <= 1.001:
        return (bw, bh)

    out_w = max(64, min(bw, int(round(bw / z))))
    out_h = max(48, min(bh, int(round(bh / z))))
    if out_w > 64 and out_w % 2 == 1:
        out_w -= 1
    if out_h > 48 and out_h % 2 == 1:
        out_h -= 1
    return (out_w, out_h)


def compute_scaler_crop(
    base_crop: tuple[int, int, int, int],
    zoom: float,
    pan_x: float = 0.5,
    pan_y: float = 0.5,
    min_size: tuple[int, int] = (64, 48),
) -> tuple[int, int, int, int]:
    """Compute an even-aligned Picamera2 ScalerCrop (x, y, w, h) inside base_crop."""
    bx, by, bw, bh = (int(base_crop[0]), int(base_crop[1]), int(base_crop[2]), int(base_crop[3]))
    min_w = max(2, min(bw, int(min_size[0])))
    min_h = max(2, min(bh, int(min_size[1])))
    z = max(1.0, min(8.0, float(zoom)))

    if z <= 1.001:
        return (bx, by, bw, bh)

    cw = max(min_w, min(bw, int(round(bw / z))))
    ch = max(min_h, min(bh, int(round(bh / z))))
    cw -= cw % 2
    ch -= ch % 2
    cw = max(2, min(bw, cw))
    ch = max(2, min(bh, ch))

    max_dx = max(0, bw - cw)
    max_dy = max(0, bh - ch)
    dx = int(round(max_dx * max(0.0, min(1.0, float(pan_x)))))
    dy = int(round(max_dy * max(0.0, min(1.0, float(pan_y)))))
    x = bx + dx
    y = by + dy
    x -= x % 2
    y -= y % 2
    x = max(bx, min(bx + max_dx, x))
    y = max(by, min(by + max_dy, y))
    return (x, y, cw, ch)


def select_sensor_mode(
    sensor_modes: list[dict[str, Any]],
    target_fps: float,
    min_width: int = 0,
    min_height: int = 0,
) -> dict[str, Any] | None:
    """Pick the best camera sensor mode capable of hitting `target_fps`.

    On Raspberry Pi Camera Module 3 (IMX708), this picks:
      - 2304x1296 (56 fps) when target_fps <= 56
      - 1536x864  (120 fps) when target_fps > 56
    If no mode reaches `target_fps`, returns the highest-FPS mode available.
    """
    valid: list[dict[str, Any]] = []
    for mode in sensor_modes or []:
        if not isinstance(mode, dict):
            continue
        size = mode.get("size")
        fps = mode.get("fps")
        if not (isinstance(size, (tuple, list)) and len(size) == 2 and fps is not None):
            continue
        w, h = int(size[0]), int(size[1])
        if w <= 0 or h <= 0 or float(fps) <= 0.0:
            continue
        valid.append(mode)

    if not valid:
        return None

    desired = max(1.0, float(target_fps))
    fast_enough = [m for m in valid if float(m["fps"]) >= desired - 0.5]
    if fast_enough:
        large_enough = [
            m for m in fast_enough if int(m["size"][0]) >= int(min_width) and int(m["size"][1]) >= int(min_height)
        ]
        pool = large_enough or fast_enough
        # Maximize resolution (best sharpness & ScalerCrop headroom) while still hitting target_fps.
        return max(pool, key=lambda m: (int(m["size"][0]) * int(m["size"][1]), float(m["fps"])))

    # No mode reaches target_fps: pick the fastest sensor readout mode available.
    return max(valid, key=lambda m: (float(m["fps"]), int(m["size"][0]) * int(m["size"][1])))


class LiveConfig:
    """Thread-safe wrapper around TrackerConfig supporting live tuning."""

    def __init__(self, initial: TrackerConfig) -> None:
        self._lock = threading.Lock()
        self._cfg = initial.clamped()

    def snapshot(self) -> TrackerConfig:
        with self._lock:
            return TrackerConfig(**asdict(self._cfg))

    def update(self, patch: dict[str, Any]) -> TrackerConfig:
        with self._lock:
            data = asdict(self._cfg)
            for key, value in patch.items():
                if key not in LIVE_CONFIG_KEYS:
                    continue
                current = data[key]
                if isinstance(current, bool):
                    data[key] = bool(value)
                elif isinstance(current, int):
                    data[key] = int(round(float(value)))
                elif isinstance(current, float):
                    data[key] = float(value)
                elif isinstance(current, str):
                    data[key] = str(value).strip().lower()
            self._cfg = TrackerConfig(**data).clamped()
            return TrackerConfig(**asdict(self._cfg))


DEFAULT_SETTINGS_FILE = "settings.json"
DEFAULT_CONFIGS_DIR = Path("configs")
DEFAULT_PROFILE_NAME = "default"
_SAFE_CONFIG_NAME_RE = re.compile(r"[^A-Za-z0-9._-]+")


def load_saved_settings(path: str | Path) -> dict[str, Any]:
    """Load saved live config keys from a local JSON file; returns {} if missing/invalid."""
    p = Path(path)
    if not p.is_file():
        return {}
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return {}
    if not isinstance(raw, dict):
        return {}
    return {k: v for k, v in raw.items() if k in LIVE_CONFIG_KEYS}


def load_active_config_name(path: str | Path) -> Optional[str]:
    """Read optional active_config name stored in settings.json."""
    p = Path(path)
    if not p.is_file():
        return None
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return None
    if not isinstance(raw, dict):
        return None
    val = raw.get("active_config")
    if not isinstance(val, str) or not val.strip():
        return None
    try:
        return sanitize_config_name(val)
    except ValueError:
        return None


def save_settings(path: str | Path, cfg: TrackerConfig, active_config: Optional[str] = None) -> Path:
    """Atomically write live config keys (and optional active profile name) to a local JSON file."""
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    data: dict[str, Any] = {k: getattr(cfg, k) for k in sorted(LIVE_CONFIG_KEYS)}
    if active_config:
        data["active_config"] = sanitize_config_name(active_config)
    tmp = p.with_suffix(p.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, p)
    return p


def sanitize_config_name(name: str) -> str:
    """Normalize a user-provided config profile name into a safe filename stem."""
    raw = str(name or "").strip()
    if raw.lower().endswith(".json"):
        raw = raw[:-5]
    cleaned = _SAFE_CONFIG_NAME_RE.sub("_", raw).strip("._-")
    if not cleaned or cleaned in (".", ".."):
        raise ValueError("Invalid config name")
    return cleaned[:64]


def resolve_config_path(name: str, configs_dir: str | Path = DEFAULT_CONFIGS_DIR) -> Path:
    """Resolve a profile JSON path safely within configs_dir."""
    base = Path(configs_dir)
    base.mkdir(parents=True, exist_ok=True)
    safe = sanitize_config_name(name)
    candidate = (base / f"{safe}.json").resolve()
    if candidate.parent != base.resolve():
        raise ValueError("Invalid config path")
    return candidate


def list_config_profiles(configs_dir: str | Path = DEFAULT_CONFIGS_DIR) -> list[str]:
    """Return sorted names of saved config profiles, keeping 'default' first when present."""
    base = Path(configs_dir)
    if not base.is_dir():
        return []
    names = [entry.stem for entry in base.iterdir() if entry.is_file() and entry.suffix.lower() == ".json"]
    names.sort(key=lambda n: (0 if n == DEFAULT_PROFILE_NAME else 1, n.lower()))
    return names


def ensure_default_profile(cfg: TrackerConfig, configs_dir: str | Path = DEFAULT_CONFIGS_DIR) -> str:
    """Ensure the built-in 'default' profile JSON exists in configs_dir."""
    path = resolve_config_path(DEFAULT_PROFILE_NAME, configs_dir=configs_dir)
    if not path.is_file():
        save_settings(path, cfg)
    return DEFAULT_PROFILE_NAME


def save_config_profile(
    name: str,
    cfg: TrackerConfig,
    configs_dir: str | Path = DEFAULT_CONFIGS_DIR,
) -> str:
    """Atomically save a named config profile JSON and return its sanitized name."""
    path = resolve_config_path(name, configs_dir=configs_dir)
    save_settings(path, cfg)
    return path.stem


def load_config_profile(name: str, configs_dir: str | Path = DEFAULT_CONFIGS_DIR) -> tuple[str, dict[str, Any]]:
    """Load a named config profile JSON; raises FileNotFoundError if missing."""
    path = resolve_config_path(name, configs_dir=configs_dir)
    if not path.is_file():
        raise FileNotFoundError(f"Config not found: {path.stem}")
    return path.stem, load_saved_settings(path)


def delete_config_profile(name: str, configs_dir: str | Path = DEFAULT_CONFIGS_DIR) -> tuple[str, bool]:
    """Delete a named config profile JSON. The 'default' profile cannot be deleted."""
    path = resolve_config_path(name, configs_dir=configs_dir)
    if path.stem == DEFAULT_PROFILE_NAME:
        raise ValueError("Cannot delete default profile")
    if not path.is_file():
        return path.stem, False
    path.unlink()
    return path.stem, True
