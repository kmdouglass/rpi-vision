# HTTP API

The app on the Pi serves an HTTP API, so that a program on another machine can control the camera and take raw
frames. It is the second front end on the same `CameraService` as the touch screen (see [design.md](design.md)),
reached over the direct Ethernet link described in [pc-link.md](pc-link.md).

> **Status:** version 1 is implemented (`rpi_vision/api.py`) and tested on the simulated camera, not yet on
> the Pi.

## Goals

- **Programs first.** The main client is Python software on the microscope PC. JSON carries state and settings; raw
  frames come as `.npy`, which `numpy.load` reads with their shape and type. A browser page is a later addition.
- **Data where it is needed.** A client can take frames over the link and save them itself, or ask the Pi to save a
  capture to its SD card and download the files later, or both. The Pi does not always have the PC attached, and the
  PC does not always have the touch screen, so neither path depends on the other.
- **One camera, several front ends.** Settings changed over the API show on the touch screen at once, and the
  reverse. A client can lock the touch screen while a script runs.
- **Few dependencies.** The server uses the standard library's `http.server.ThreadingHTTPServer`, one daemon
  thread per connection, so the long-lived stream and events responses do not block other requests. Only the JPEG
  previews need a package, Pillow, which Raspberry Pi OS provides (`python3-pil`); without it they answer `501`. The
  Pi keeps working offline with its apt packages.

Out of scope for version 1: sequence acquisition (streaming every frame to the client), Micro-Manager integration,
and authentication.

## Running it

| Command | What runs |
|---|---|
| `rpi-vision gui` | The touch screen only, as now. |
| `rpi-vision gui --http` | The touch screen and the API. |
| `rpi-vision serve` | The API only, without a display. |

The server listens on port 8080 (`--http-port` changes it). `serve` runs until it gets SIGTERM or Ctrl+C.

## Safety on the link

There is no authentication. That is acceptable because the link connects the Pi and the PC and nothing else, and the
server enforces it:

- **It answers only on the link.** The server listens on IPv4 only, and accepts a connection only if it arrived at
  a link-local address (`169.254.0.0/16`) or at the loopback address, and closes any other at once. This holds even
  if the Pi also has Wi-Fi or is plugged into a network with DHCP, and it keeps working when the link-local address
  appears late or changes, which binding to one address would not.
- **It refuses unknown host names.** A request whose `Host` header is not `<hostname>.local`, `<hostname>`,
  `localhost` or an IP address of the link gets `421 Misdirected Request`. This stops DNS rebinding, by which a web
  page open in the PC's browser could otherwise reach the Pi under a name of its own.
- **Requests that change something must say `Content-Type: application/json`,** even when their body is empty, or
  they get `415 Unsupported Media Type`. A web page can send a form or a body-less `POST` to another host without
  asking, but not a JSON request: the browser must first ask the server's permission (a CORS preflight), which the
  server never grants. So a page in the PC's browser cannot change settings or start captures. With `requests`,
  `json={}` sets the header.

## Conventions

- Every path starts with `/api/v1`. A change that breaks clients gets `/api/v2`.
- Request and response bodies are JSON (`application/json`), except frames and files.
- Times are in microseconds (`exposure_us`), as in libcamera. Timestamps are ISO 8601 in UTC.
- Pixel values are native digital numbers (0 to 4095 for the IMX477's 12 bits), with the black level **not**
  subtracted, exactly as in the `.npy` files the app saves. The black level is in the metadata.
- Errors return a status code and `{"error": "<what went wrong>"}`:

| Status | When |
|---|---|
| `400 Bad Request` | The body is not valid JSON, or a field has the wrong type or an unknown name. |
| `404 Not Found` | No such path, capture or file. |
| `405 Method Not Allowed` | The path exists, but not with this method. |
| `409 Conflict` | A capture is already running, or the lock is held by another client. |
| `415 Unsupported Media Type` | A request that changes something is not `application/json`. |
| `421 Misdirected Request` | The `Host` header names an unknown host. |
| `423 Locked` | Another client holds the lock and the request does not carry its token. |
| `501 Not Implemented` | A JPEG preview was asked for, and Pillow is not installed. |
| `503 Service Unavailable` | The camera has not delivered a frame yet, or the app is stopping. |
| `504 Gateway Timeout` | No frame with the current settings arrived in time. |

## Endpoints

### `GET /api/v1/camera`

What the camera is and can do. It does not change while the app runs.

```json
{
  "model": "imx477",
  "modes": [
    {"index": 0, "width": 2028, "height": 1520, "bit_depth": 12, "binning": 2, "max_fps": 45.19,
     "max_frames": 87, "exposure_limits_us": [56.0, 674181621.0]},
    {"index": 1, "width": 4056, "height": 3040, "bit_depth": 12, "binning": 1, "max_fps": 11.72,
     "max_frames": 21, "exposure_limits_us": [110.0, 694422939.0]}
  ],
  "exposure_limits_us": [56.0, 694422939.0],
  "gain_limits": [1.0, 22.26],
  "supports_dng": true,
  "software": {"app": "0.1.0", "python": "3.13.5", "packages": {"python3-picamera2": "0.3.31-1"}}
}
```

### `GET /api/v1/state`

Everything a client needs to show the camera's state, in one request.

```json
{
  "settings": {"exposure_us": 10000.0, "gain": 1.0, "mode_index": 0, "roi": null, "n_frames": 1,
               "save_npy": true, "save_dng": false, "label": ""},
  "busy": false,
  "message": "Ready",
  "error": null,
  "latest_sequence": 1234,
  "lock": {"held": true, "client": "microscope-pc", "expires_in_s": 24.0}
}
```

### `GET /api/v1/settings` and `PATCH /api/v1/settings`

`GET` returns the settings. `PATCH` changes the fields it names and leaves the others:

```json
{"exposure_us": 50000, "gain": 2.0, "roi": [512, 384, 1024, 768]}
```

The response is the settings now in force, after the same checks the touch screen's changes go through: values are
clamped to the camera's limits (the exposure to those of the sensor mode, which `GET /camera` lists per mode), the
ROI is aligned to even pixels so it keeps the Bayer order, and `save_npy` stays on unless `save_dng` is on. A client
compares the response with what it asked for to see what was clamped.

The ROI is `[x, y, width, height]` in the pixels of the sensor mode, or `null` for the full frame:

- An `roi` sent with a new `mode_index` is in the new mode's pixels. A new `mode_index` without an `roi` rescales the
  current ROI to the new mode, as on the touch screen.
- An ROI that would be smaller than 16 pixels in either direction once clamped to the frame is a `400`, rather than
  silently becoming the full frame.

An unknown field, a wrong type or an invalid ROI is a `400`, and nothing is changed.

### `POST /api/v1/snap`

Waits for the next frame taken with the current settings, then returns it. This is how a client takes an image
after changing a setting: a frame that started before the change is never returned.

The sensor cannot always hit the requested exposure exactly (it rounds to whole lines), so "taken with the current
settings" means what it means for captures on the touch screen: the first frame after the change whose exposure and
gain are within 3% of the request. If none is after 15 frames, the snap returns the 15th with `"settled": false`, as
a capture would. The metadata gives the requested and the actual values, so a client sees the difference.

- Query: `timeout` in seconds, default 5 plus 20 exposure times, after which the answer is `504`.
- Response: `application/x-npy`, a 2D `uint16` array of the frame, cropped to the ROI, and its metadata as compact
  JSON in the `X-Rpi-Vision-Metadata` header.

```json
{"sequence": 1240, "timestamp": "2026-12-22T10:15:03.120Z", "mode_index": 0, "roi": [512, 384, 1024, 768],
 "settled": true, "requested": {"exposure_us": 50000, "gain": 2.0}, "exposure_us": 49987, "gain": 2.0,
 "bit_depth": 12, "black_levels": [256.0, 256.0, 256.0, 256.0],
 "bayer_order": "RGGB", "sensor_temperature_c": 41.0}
```

The metadata goes in a header because the `.npy` header cannot hold extra fields, and a header keeps the body
loadable as it is:

```python
import io, json, numpy as np, requests

r = requests.post("http://raspberrypi.local:8080/api/v1/snap", json={})
r.raise_for_status()
frame = np.load(io.BytesIO(r.content))
meta = json.loads(r.headers["X-Rpi-Vision-Metadata"])
```

A snap does not save anything on the Pi.

### `GET /api/v1/frames/latest`

The newest frame, without waiting. It may predate a recent change of settings.

- Query: `format=npy` (default, as for `snap`) or `format=jpeg` (a demosaiced, gamma-corrected preview, for viewing
  only).

### `POST /api/v1/captures` and `GET /api/v1/captures`

`POST` starts a capture on the Pi, exactly like the touch screen's capture button: a burst of `n_frames` saved to the
SD card in the formats the settings choose, with the JSON metadata file. It returns `202 Accepted` at once with the
capture's id, `{"id": 7}`, or `409` if a capture is still running or being written. The `capture` event (below)
carries the same id when that capture is done, so a client knows which capture is its own when the touch screen
captures too. Ids count up from 1 while the app runs.

`GET` lists the captures since the app started, newest first:

```json
[
  {"id": 7, "name": "20261222/20261222_101503_120_bfp", "requested_at": "2026-12-22T10:15:03.098+00:00",
   "finished_at": "2026-12-22T10:15:04.512+00:00", "n_frames": 1, "settled": true, "error": null,
   "files": ["/api/v1/files/20261222/20261222_101503_120_bfp.npy",
             "/api/v1/files/20261222/20261222_101503_120_bfp.json"]}
]
```

The names are those of the files on the SD card (see the README's *Files*). A capture with DNG on lists one
`<name>_000.dng`, `<name>_001.dng`, ... per frame as well. Clients use the `files` URLs rather than building them.

### `GET /api/v1/files/<YYYYMMDD>/<file name>`

Downloads a file from the capture folder. Only files in a date folder of the capture folder can be named; any other
path is a `404`. Captures from earlier sessions are there too, if their names are known.

### `GET /api/v1/stream.mjpg`

The live view as an MJPEG stream, for a browser or a viewer. Frames are previews, not data.

### `GET /api/v1/events`

A [Server-Sent Events](https://html.spec.whatwg.org/multipage/server-sent-events.html) stream, so that clients learn
of changes without polling. Each event has an `id`, and a client that reconnects with `Last-Event-ID` gets the
events it missed, of the last 256 (after the app restarts, only new ones). A comment line every 15 s keeps the connection open. Each event carries JSON:

| Event | Sent when | Data |
|---|---|---|
| `settings` | The settings change, from any front end. | The settings now in force. |
| `capture` | A capture finishes or fails. | The entry from `GET /captures`. |
| `lock` | The lock is taken, released or expires. | The `lock` object from `/state`. |
| `error` | The camera reports an error. | `{"error": "..."}` |

### The lock: `POST`, `DELETE /api/v1/lock`

A client takes the lock so that a script runs without the touch screen or another client changing the settings.

- `POST /api/v1/lock` with `{"client": "microscope-pc"}` takes it and returns `{"token": "<random>", "held":
  true, "client": "microscope-pc", "expires_in_s": 30}`. The client name is 1 to 64 characters. Posting again with
  the token in an `X-Lock-Token` header renews it (the name can then be left out). If another client holds it, the
  answer is `409`; so it is if the token no longer holds the lock, because the lock expired or was released. The
  client then takes it again without the old token, knowing that the settings may have changed meanwhile.
- While the lock is held, a request that changes something (`PATCH /settings`, `POST /snap`, `POST /captures`) must
  carry the token in `X-Lock-Token`, or it gets `423 Locked`. Reading state, frames, files, the stream and events
  needs no token.
- The touch screen shows that the camera is controlled by `<client>` and disables its controls, but keeps the live
  view.
- `DELETE /api/v1/lock` with the token releases it (`204`). Releasing a lock nobody holds does nothing; releasing
  another client's is a `423`.
- **The lock expires** 30 s after it was last taken or renewed, so that a script that crashes does not leave the
  touch screen locked. A request that carries the token renews the lock, and the lock does not expire while such a
  request is in progress, so a snap with a long exposure keeps it; the 30 s count from when the request ends. The
  stream and the events, which stay open, neither keep nor renew it. A
  script that pauses between requests renews it with `POST /lock`, for example every 10 s.

Without the lock, the front ends take turns: the last change wins, and every front end sees it.

## A client in a few lines

```python
import io, json, numpy as np, requests

PI = "http://raspberrypi.local:8080/api/v1"
s = requests.Session()

token = s.post(f"{PI}/lock", json={"client": "exposure-series"}).json()["token"]
s.headers["X-Lock-Token"] = token
try:
    for exposure_us in (1_000, 2_000, 4_000, 8_000):
        applied = s.patch(f"{PI}/settings", json={"exposure_us": exposure_us}).json()
        r = s.post(f"{PI}/snap", json={})
        r.raise_for_status()
        frame = np.load(io.BytesIO(r.content))
        meta = json.loads(r.headers["X-Rpi-Vision-Metadata"])
        np.save(f"exposure_{applied['exposure_us']:.0f}us.npy", frame)
finally:
    s.delete(f"{PI}/lock", json={})
```

Each request carries the token, so the lock stays renewed while the series runs.
