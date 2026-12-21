"""An optional web server for the camera service: a live preview, the same controls as the touch screen, a capture
button, and downloads of this session's captures, over the lab network.

It uses only the standard library's HTTP server and Pillow (for JPEG). It has no authentication: run it only on a
network you trust, or bind it to localhost and reach it through an SSH tunnel.
"""

from __future__ import annotations

import io
import json
import logging
import math
import os
import shutil
import threading
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote, unquote, urlsplit

from . import preview
from .service import CameraService
from .settings import Roi

log = logging.getLogger(__name__)

STREAM_MAX_FPS = 10.0
MAX_BODY_BYTES = 16_384
SETTING_TYPES: dict[str, type] = {
    "exposure_us": float,
    "gain": float,
    "mode_index": int,
    "n_frames": int,
    "save_npy": bool,
    "save_dng": bool,
    "label": str,
}


def encode_jpeg(rgb: Any, quality: int = 80) -> bytes:
    from PIL import Image  # deferred so that the module imports without Pillow

    buffer = io.BytesIO()
    Image.fromarray(rgb).save(buffer, "JPEG", quality=quality)
    return buffer.getvalue()


def parse_settings(body: dict[str, Any]) -> dict[str, Any]:
    """Settings changes from a JSON body, type-checked. Unknown keys are an error."""
    changes: dict[str, Any] = {}
    for key, value in body.items():
        if key == "roi":
            if value is None:
                changes["roi"] = None
            elif isinstance(value, list) and len(value) == 4 and all(isinstance(v, (int, float)) for v in value):
                x, y, w, h = (float(v) for v in value)
                if not all(math.isfinite(v) for v in (x, y, w, h)):
                    raise ValueError("roi values must be finite")
                changes["roi"] = Roi(round(x), round(y), round(w), round(h))
            else:
                raise ValueError("roi must be null or [x, y, width, height]")
        elif key in SETTING_TYPES:
            kind = SETTING_TYPES[key]
            if kind is bool and not isinstance(value, bool):
                raise ValueError(f"{key} must be true or false")
            if kind in (int, float) and (isinstance(value, bool) or not isinstance(value, (int, float))):
                raise ValueError(f"{key} must be a number")
            if kind is float and not math.isfinite(value):
                raise ValueError(f"{key} must be finite")
            if kind is str and not isinstance(value, str):
                raise ValueError(f"{key} must be a string")
            changes[key] = kind(value)
        else:
            raise ValueError(f"unknown setting {key!r}")
    return changes


def state(service: CameraService) -> dict[str, Any]:
    """Everything the page shows, as JSON."""
    s = service.settings
    frame = service.latest_frame()
    stats = None
    if frame is not None:
        st = preview.exposure_stats(frame, s.roi)
        stats = {
            "max_dn": st.max_dn,
            "mean_dn": round(st.mean_dn, 1),
            "black_dn": st.black_dn,
            "white_dn": st.white_dn,
            "saturated_fraction": st.saturated_fraction,
            "headroom_stops": None if math.isinf(st.headroom_stops) else round(st.headroom_stops, 2),
            "exposure_us": st.exposure_us,
            "gain": st.gain,
        }
    return {
        "model": service.model,
        "settings": {
            "exposure_us": s.exposure_us,
            "gain": s.gain,
            "mode_index": s.mode_index,
            "roi": s.roi.as_list() if s.roi else None,
            "n_frames": s.n_frames,
            "save_npy": s.save_npy,
            "save_dng": s.save_dng,
            "label": s.label,
        },
        "limits": {
            "exposure_us": list(service.exposure_limits),
            "gain": list(service.gain_limits),
            "n_frames": [1, service.max_frames()],
        },
        "supports_dng": service.backend.supports_dng,
        "modes": [{"index": i, "label": m.label, "size": list(m.size)} for i, m in enumerate(service.modes)],
        "frame_size": list(service.mode.size),
        "busy": service.busy,
        "message": service.message,
        "error": service.error,
        "stats": stats,
        "captures": [
            {
                "name": c.name,
                "n_frames": c.n_frames,
                "settled": c.settled,
                "finished": c.finished.isoformat(),
                "error": c.error,
                "files": [{"name": f.name, "url": f"/files/{quote(c.name)}/{quote(f.name)}"} for f in c.files],
            }
            for c in service.captures()[:50]
        ],
    }


class WebServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address: tuple[str, int], service: CameraService) -> None:
        super().__init__(address, Handler)
        self.service = service
        self.stopping = threading.Event()
        self._thread: threading.Thread | None = None

    @property
    def url(self) -> str:
        host, port = self.server_address[:2]
        if host in ("0.0.0.0", "::", ""):
            import socket

            host = socket.gethostname() + ".local"
        return f"http://{host}:{port}/"

    def start_background(self) -> None:
        self._thread = threading.Thread(target=self.serve_forever, name="rpi-vision-web", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self.stopping.set()
        self.shutdown()
        self.server_close()

    def find_file(self, capture_name: str, file_name: str) -> Path | None:
        """A file of this session's captures, by name; nothing else on disk can be served."""
        for capture in self.service.captures():
            if capture.name == capture_name:
                for f in capture.files:
                    if f.name == file_name and f.is_file():
                        return f
        return None


class Handler(BaseHTTPRequestHandler):
    server: WebServer
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:
        log.debug("%s " + format, self.address_string(), *args)

    # Responses

    def _send(self, status: int, body: bytes, content_type: str, headers: dict[str, str] | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _send_file(self, path: Path) -> None:
        """Stream a file in chunks; bursts can be hundreds of MB."""
        with path.open("rb") as f:
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(os.fstat(f.fileno()).st_size))
            self.send_header("Content-Disposition", f'attachment; filename="{path.name}"')
            self.end_headers()
            if self.command != "HEAD":
                shutil.copyfileobj(f, self.wfile, 1 << 20)

    def _json(self, value: Any, status: int = HTTPStatus.OK) -> None:
        self._send(status, json.dumps(value).encode(), "application/json")

    def _error(self, status: int, message: str) -> None:
        self._json({"error": message}, status)

    # Routes

    def do_GET(self) -> None:
        url = urlsplit(self.path)
        query = {k: v[-1] for k, v in parse_qs(url.query).items()}
        service = self.server.service
        if url.path == "/":
            self._send(HTTPStatus.OK, PAGE.encode(), "text/html; charset=utf-8")
        elif url.path == "/api/state":
            self._json(state(service))
        elif url.path == "/preview.jpg":
            frame = service.latest_frame()
            if frame is None:
                self._error(HTTPStatus.SERVICE_UNAVAILABLE, "no frame yet")
                return
            self._send(HTTPStatus.OK, self._jpeg(frame, query), "image/jpeg")
        elif url.path == "/stream.mjpg":
            self._stream(query)
        elif url.path.startswith("/files/"):
            parts = url.path.split("/")
            path = self.server.find_file(unquote(parts[2]), unquote(parts[3])) if len(parts) == 4 else None
            if path is None:
                self._error(HTTPStatus.NOT_FOUND, "no such file")
                return
            self._send_file(path)
        else:
            self._error(HTTPStatus.NOT_FOUND, "not found")

    def do_POST(self) -> None:
        service = self.server.service
        url = urlsplit(self.path)
        if not self._same_origin():
            self._error(HTTPStatus.FORBIDDEN, "cross-origin request refused")
            return
        try:
            body = self._read_json()
        except (ValueError, TypeError) as exc:
            self._error(HTTPStatus.BAD_REQUEST, str(exc))
            return
        if url.path == "/api/settings":
            try:
                changes = parse_settings(body)
            except ValueError as exc:
                self._error(HTTPStatus.BAD_REQUEST, str(exc))
                return
            service.update(**changes)
            self._json(state(service))
        elif url.path == "/api/capture":
            if not service.request_capture():
                self._error(HTTPStatus.CONFLICT, "a capture is still running or being saved")
                return
            self._json(state(service))
        else:
            self._error(HTTPStatus.NOT_FOUND, "not found")

    def _same_origin(self) -> bool:
        """Refuse requests that another web page in the user's browser makes: a page cannot send a JSON content type
        to another origin without a CORS preflight, which this server never grants, and a browser always sends
        Origin on cross-origin POSTs, which must then name this server's host (this also stops DNS rebinding)."""
        content_type = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if content_type != "application/json":
            return False
        origin = self.headers.get("Origin")
        if origin is None:
            return True  # not a browser, for example curl or a script
        return urlsplit(origin).netloc == (self.headers.get("Host") or "")

    def _read_json(self) -> dict[str, Any]:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError as exc:
            raise ValueError("invalid Content-Length") from exc
        if length < 0 or length > MAX_BODY_BYTES:
            raise ValueError("invalid or too large request body")
        raw = self.rfile.read(length) if length else b"{}"
        try:
            body = json.loads(raw or b"{}")
        except json.JSONDecodeError as exc:
            raise ValueError(f"invalid JSON: {exc}") from exc
        if not isinstance(body, dict):
            raise TypeError("the body must be a JSON object")
        return body

    def _jpeg(self, frame: Any, query: dict[str, str]) -> bytes:
        settings = self.server.service.settings
        view = preview.View(
            max_width=_int(query.get("w"), 800, 64, 4096),
            max_height=_int(query.get("h"), 600, 64, 4096),
            zoom_to_roi=query.get("zoom") == "1",
            stretch=query.get("stretch") == "1",
        )
        return encode_jpeg(preview.render(frame, settings.roi, view).rgb)

    def _stream(self, query: dict[str, str]) -> None:
        service = self.server.service
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        sequence = -1
        last = 0.0
        try:
            while not self.server.stopping.is_set():
                frame = service.wait_for_frame(sequence, timeout=1.0)
                if frame is None:
                    continue
                sequence = frame.sequence
                wait = last + 1.0 / STREAM_MAX_FPS - time.monotonic()
                if wait > 0:
                    time.sleep(wait)
                last = time.monotonic()
                jpeg = self._jpeg(frame, query)
                self.wfile.write(
                    b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: "
                    + str(len(jpeg)).encode()
                    + b"\r\n\r\n"
                    + jpeg
                    + b"\r\n"
                )
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            pass


def _int(text: str | None, default: int, low: int, high: int) -> int:
    try:
        return min(max(int(text or default), low), high)
    except ValueError:
        return default


def serve(service: CameraService, host: str, port: int) -> WebServer:
    """Start the web server in a background thread and return it."""
    server = WebServer((host, port), service)
    server.start_background()
    return server


PAGE = (Path(__file__).with_name("web_page.html")).read_text(encoding="utf-8")
