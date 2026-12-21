"""Writing captures to disk: a stack of raw frames as .npy, optional DNGs, and a JSON file with the metadata.

A capture of N frames with base name `B` writes:

- `B.npy`: uint16 array of shape (N, height, width), the raw Bayer mosaic of the ROI (or the whole frame) in native
  DN, black level included. Offsets are even, so the Bayer order of the crop is that of the frame.
- `B_000.dng`, `B_001.dng`, ...: if DNG is on, each whole frame (never cropped), as the camera library wrote it.
- `B.json`: everything needed to interpret the frames (see `capture_metadata`).
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Mapping
from datetime import datetime
from pathlib import Path
from typing import Any

import numpy as np

from . import __version__
from .backend import Frame, SensorMode
from .settings import Roi, Settings
from .versions import SoftwareVersions


def slugify(label: str) -> str:
    """A label made safe for a file name: lowercase ASCII letters and digits joined by single underscores."""
    return "_".join(re.findall(r"[a-z0-9]+", label.lower()))[:60]


def capture_base(out_dir: Path, when: datetime, label: str) -> Path:
    """A new, unused base path for a capture: `<out_dir>/<YYYYMMDD>/<YYYYMMDD>_<HHMMSS>_<ms>[_label]`.

    `when` should be in UTC; the names sort in time order. A suffix makes the name unique if it is taken.
    """
    day_dir = out_dir / when.strftime("%Y%m%d")
    stem = when.strftime("%Y%m%d_%H%M%S_") + f"{when.microsecond // 1000:03d}"
    slug = slugify(label)
    if slug:
        stem += "_" + slug
    base = day_dir / stem
    n = 1
    while any(base.parent.glob(base.name + ".*")) or any(base.parent.glob(base.name + "_[0-9][0-9][0-9].dng")):
        n += 1
        base = day_dir / f"{stem}_{n}"
    return base


def dng_path(base: Path, index: int) -> Path:
    return base.with_name(f"{base.name}_{index:03d}.dng")


def to_jsonable(value: Any) -> Any:
    """Metadata from libcamera converted to plain JSON types; anything unknown becomes its string."""
    if isinstance(value, Mapping):
        return {str(k): to_jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [to_jsonable(v) for v in value]
    if isinstance(value, np.ndarray):
        return to_jsonable(value.tolist())
    if isinstance(value, np.generic):
        return to_jsonable(value.item())
    if isinstance(value, float):
        return value if math.isfinite(value) else str(value)
    if isinstance(value, (bool, int, str)) or value is None:
        return value
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


def capture_metadata(
    *,
    base: Path,
    frames: list[Frame],
    settings: Settings,
    roi: Roi | None,
    mode: SensorMode,
    camera_model: str,
    software: SoftwareVersions,
    settled: bool,
    requested_at: datetime,
) -> dict[str, Any]:
    """The JSON metadata of a capture.

    Top-level `exposure_time_us`, `analogue_gain`, `black_level_dn` and `timestamp_utc` describe the first frame, for
    convenience; `frames` lists each frame's own values and its full libcamera metadata.
    """
    first = frames[0]
    return to_jsonable(
        {
            "app": "rpi-vision",
            "app_version": __version__,
            "software": software.as_dict(),
            "label": settings.label,
            "camera_model": camera_model,
            "requested_at_utc": requested_at,
            "timestamp_utc": first.received,
            "n_frames": len(frames),
            "files": {
                "npy": base.name + ".npy" if settings.save_npy else None,
                "dng": [f.dng_path.name for f in frames if f.dng_path is not None],
            },
            "npy_layout": "uint16 (frame, row, column), raw Bayer mosaic in native DN, black level included",
            "sensor_mode": {
                "size": list(mode.size),
                "bit_depth": mode.bit_depth,
                "binning": mode.binning,
                "crop_limits": list(mode.crop_limits),
            },
            "frame_size": list(mode.size),
            "roi": roi.as_list() if roi is not None else None,
            "bayer_order": first.bayer_order,
            "bit_depth": first.bit_depth,
            "white_level_dn": first.white_level,
            "black_level_dn": list(first.black_levels),
            "black_level_order": "R, Gr, Gb, B (as libcamera's SensorBlackLevels)",
            "requested_exposure_time_us": settings.exposure_us,
            "requested_analogue_gain": settings.gain,
            "exposure_time_us": first.exposure_us,
            "analogue_gain": first.analogue_gain,
            "settled": settled,
            "frames": [
                {
                    "index": i,
                    "timestamp_utc": f.received,
                    "sequence": f.sequence,
                    "exposure_time_us": f.exposure_us,
                    "analogue_gain": f.analogue_gain,
                    "dng": f.dng_path.name if f.dng_path is not None else None,
                    "libcamera_metadata": f.metadata,
                }
                for i, f in enumerate(frames)
            ],
        }
    )


def write_capture(base: Path, frames: list[Frame], metadata: dict[str, Any], save_npy: bool) -> list[Path]:
    """Write the .npy stack of the frames' raw arrays (if asked) and the JSON file; return the paths written, DNGs
    included. The frames must already be cropped to the ROI (`crop`)."""
    base.parent.mkdir(parents=True, exist_ok=True)
    written = [f.dng_path for f in frames if f.dng_path is not None]
    if save_npy:
        npy = base.with_name(base.name + ".npy")
        # Frame by frame into the file, so that writing needs no second copy of the burst in memory.
        stack = np.lib.format.open_memmap(npy, mode="w+", dtype=np.uint16, shape=(len(frames), *frames[0].raw.shape))
        for i, frame in enumerate(frames):
            stack[i] = frame.raw
        stack.flush()
        del stack
        written.append(npy)
    json_path = base.with_name(base.name + ".json")
    json_path.write_text(json.dumps(metadata, indent=2) + "\n")
    written.append(json_path)
    return written


def crop(raw: np.ndarray, roi: Roi | None) -> np.ndarray:
    """A copy of the ROI of a raw frame (the whole frame without one), so that the frame's buffer can be dropped."""
    if roi is None:
        return raw.copy()
    return raw[roi.y : roi.y + roi.height, roi.x : roi.x + roi.width].copy()
