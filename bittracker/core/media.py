"""Local video recording, upload/download file management, and safe path helpers."""

from __future__ import annotations

from datetime import datetime
import os
from pathlib import Path
import re
import threading
import time
from typing import Any, BinaryIO, Optional, Tuple

VIDEOS_DIR = Path("videos")
RESULTS_DIR = VIDEOS_DIR / "results"
ALLOWED_VIDEO_EXTS = {".mp4", ".avi", ".mov", ".mkv", ".webm", ".m4v"}
MAX_UPLOAD_BYTES = 2 * 1024 * 1024 * 1024  # 2 GiB safety limit
_SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9._-]+")


def ensure_media_dirs(videos_dir: Path = VIDEOS_DIR) -> Tuple[Path, Path]:
    src_dir = Path(videos_dir)
    res_dir = src_dir / "results"
    src_dir.mkdir(parents=True, exist_ok=True)
    res_dir.mkdir(parents=True, exist_ok=True)
    return src_dir, res_dir


def sanitize_filename(name: str, default_ext: str = ".mp4") -> str:
    raw = Path(str(name or "")).name.strip()
    cleaned = _SAFE_NAME_RE.sub("_", raw).strip("._")
    if not cleaned:
        cleaned = f"video_{datetime.now().strftime('%Y%m%d_%H%M%S')}"
    p = Path(cleaned)
    ext = p.suffix.lower()
    if ext not in ALLOWED_VIDEO_EXTS:
        ext = default_ext if default_ext.lower() in ALLOWED_VIDEO_EXTS else ".mp4"
        cleaned = f"{p.stem or cleaned}{ext}"
    return cleaned


def resolve_media_path(name: str, kind: str = "source", videos_dir: Path = VIDEOS_DIR) -> Path:
    src_dir, res_dir = ensure_media_dirs(videos_dir)
    base = res_dir if kind == "result" else src_dir
    raw = str(name or "").strip()
    if not raw or "/" in raw or "\\" in raw or raw in (".", ".."):
        raise ValueError("Invalid filename")
    candidate = (base / raw).resolve()
    base_resolved = base.resolve()
    if candidate.parent != base_resolved:
        raise ValueError("Invalid file path")
    return candidate


def save_uploaded_file(
    filename: str,
    stream: BinaryIO,
    content_length: int,
    videos_dir: Path = VIDEOS_DIR,
) -> dict[str, Any]:
    if content_length <= 0:
        raise ValueError("Empty upload")
    if content_length > MAX_UPLOAD_BYTES:
        raise ValueError("File exceeds maximum upload size (2 GiB)")

    src_dir, _ = ensure_media_dirs(videos_dir)
    safe = sanitize_filename(filename, default_ext=".mp4")
    target = src_dir / safe
    if target.exists():
        stem = target.stem
        ext = target.suffix
        safe = f"{stem}_{datetime.now().strftime('%Y%m%d_%H%M%S')}{ext}"
        target = src_dir / safe

    tmp = target.with_suffix(target.suffix + ".part")
    written = 0
    try:
        with tmp.open("wb") as fh:
            remaining = content_length
            while remaining > 0:
                chunk = stream.read(min(65536, remaining))
                if not chunk:
                    break
                fh.write(chunk)
                written += len(chunk)
                remaining -= len(chunk)
        if written == 0:
            raise ValueError("No data received")
        os.replace(tmp, target)
    except Exception:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass
        raise

    st = target.stat()
    return {
        "name": target.name,
        "size_bytes": st.st_size,
        "mtime": round(st.st_mtime, 1),
        "kind": "source",
    }


def list_media(videos_dir: Path = VIDEOS_DIR) -> dict[str, list[dict[str, Any]]]:
    src_dir, res_dir = ensure_media_dirs(videos_dir)

    def _scan(folder: Path, kind: str, allowed_exts: set[str]) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        for entry in folder.iterdir():
            if not entry.is_file() or entry.suffix.lower() not in allowed_exts:
                continue
            try:
                st = entry.stat()
            except OSError:
                continue
            items.append(
                {
                    "name": entry.name,
                    "size_bytes": st.st_size,
                    "mtime": round(st.st_mtime, 1),
                    "kind": kind,
                }
            )
        items.sort(key=lambda item: item["mtime"], reverse=True)
        return items

    return {
        "sources": _scan(src_dir, "source", ALLOWED_VIDEO_EXTS),
        "results": _scan(res_dir, "result", ALLOWED_VIDEO_EXTS),
    }


def delete_media_file(name: str, kind: str = "source", videos_dir: Path = VIDEOS_DIR) -> bool:
    path = resolve_media_path(name, kind=kind, videos_dir=videos_dir)
    if not path.is_file():
        return False
    path.unlink()
    return True


def open_video_writer(base_path: Path, width: int, height: int, fps: float):
    """Open an OpenCV VideoWriter (.mp4 mp4v first, fallback to .avi MJPG)."""
    import cv2  # type: ignore

    w = max(2, int(width))
    h = max(2, int(height))
    if w % 2 == 1:
        w -= 1
    if h % 2 == 1:
        h -= 1
    safe_fps = max(1.0, min(120.0, float(fps)))

    candidates = [
        (base_path.with_suffix(".mp4"), "mp4v"),
        (base_path.with_suffix(".avi"), "MJPG"),
    ]
    for out_path, fourcc_str in candidates:
        writer = cv2.VideoWriter(str(out_path), cv2.VideoWriter_fourcc(*fourcc_str), safe_fps, (w, h))
        if writer.isOpened():
            return writer, out_path, (w, h)
        writer.release()

    raise RuntimeError("Failed to open video writer (tried mp4v and MJPG)")


class VideoRecorder:
    """Thread-safe raw video recorder writing live camera frames to local disk."""

    def __init__(self, videos_dir: Path = VIDEOS_DIR) -> None:
        self._videos_dir = Path(videos_dir)
        self._lock = threading.Lock()
        self._writer: Any = None
        self._path: Optional[Path] = None
        self._size: Tuple[int, int] = (0, 0)
        self._frames: int = 0
        self._start_ts: float = 0.0
        self._bgr_buf: Any = None

    @property
    def is_recording(self) -> bool:
        with self._lock:
            return self._writer is not None

    def start(self, width: int, height: int, fps: float) -> str:
        src_dir, _ = ensure_media_dirs(self._videos_dir)
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        with self._lock:
            if self._writer is not None:
                return self._path.name if self._path else ""
            base = src_dir / f"rec_{stamp}.mp4"
            writer, out_path, size = open_video_writer(base, width, height, fps)
            self._writer = writer
            self._path = out_path
            self._size = size
            self._frames = 0
            self._start_ts = time.monotonic()
            self._bgr_buf = None
            return out_path.name

    def write(self, gray, color=None) -> bool:
        with self._lock:
            if self._writer is None:
                return False
            import cv2  # type: ignore
            import numpy as np  # type: ignore

            src = color if color is not None else gray
            h, w = src.shape[:2]
            tw, th = self._size
            if color is None:
                if self._bgr_buf is None or self._bgr_buf.shape[:2] != (h, w):
                    self._bgr_buf = np.empty((h, w, 3), dtype=np.uint8)
                cv2.cvtColor(gray, cv2.COLOR_GRAY2BGR, dst=self._bgr_buf)
                frame = self._bgr_buf
            else:
                frame = color
            if (w, h) != (tw, th):
                frame = cv2.resize(frame, (tw, th), interpolation=cv2.INTER_AREA)
            self._writer.write(frame)
            self._frames += 1
            return True

    def stop(self) -> Optional[dict[str, Any]]:
        with self._lock:
            writer = self._writer
            path = self._path
            frames = self._frames
            start_ts = self._start_ts
            self._writer = None
            self._path = None
            self._frames = 0
            self._bgr_buf = None

        if writer is None:
            return None
        writer.release()
        if path is None or not path.exists():
            return None
        st = path.stat()
        return {
            "name": path.name,
            "frames": frames,
            "duration_s": round(max(0.0, time.monotonic() - start_ts), 2),
            "size_bytes": st.st_size,
            "kind": "source",
        }

    def status(self) -> dict[str, Any]:
        with self._lock:
            active = self._writer is not None
            return {
                "recording": active,
                "rec_file": self._path.name if (active and self._path) else None,
                "rec_frames": self._frames if active else 0,
            }
