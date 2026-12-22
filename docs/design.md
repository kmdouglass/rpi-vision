# Design

## Purpose

The app was written to image the back focal plane (BFP) of a microscope objective: the phase contrast annulus and
ring, their radii and centering, and how much light the ring passes. These measurements need images that are
**linear** in the light, so the app works on raw sensor data and never on a camera's processed output. They also need
**manual** exposure and gain and a known black level.

### Why a dedicated camera and lens

By the sine condition, a ray that leaves the sample at numerical aperture `NA` crosses the BFP at radius `f·NA`, where
`f` is the objective's focal length: the radius in any image of the BFP is linear in NA. A lens of focal length `F`
placed one focal length after the microscope's intermediate image, and focused on the BFP's image, forms an image of
the pupil with diameter

```
d ≈ 2 · (NA / M) · F
```

on the sensor, where `M` is the objective's magnification. A phone camera (`F` of about 4–7 mm) gives a pupil a few
tenths of a millimeter across, which its automatic exposure overexposes. A single achromat of about 50 mm in front of
the Raspberry Pi HQ camera gives a pupil of about 2 mm, over a thousand pixels across, read out as linear 12-bit raw
data. The scale in NA per pixel still has to be calibrated, for example from the diffraction orders of a stage
micrometer.

The IMX477 is a color sensor. For green light, such as the emission band of a GFP filter set, the app's preview and
statistics use the two green channels of the Bayer mosaic.

## Architecture

```
                           touch screen GUI (gui.py, PyQt)
                                       |
                           CameraService (service.py)  <- the only owner of the camera; thread-safe
                          /            |             \
      preview.py (green channel,   storage.py (.npy,    backend.py (protocol)
      stats, histogram)            DNG, JSON)              |-- picamera.py  (Picamera2 / libcamera)
                                                           |-- simulated.py (synthetic BFP, no hardware)
```

- **One process owns the camera.** libcamera lets only one process open it, so every front end goes through one
  `CameraService` in the same process. There are two front ends: the touch screen GUI and an HTTP API for the
  microscope PC on a direct Ethernet link ([http-api.md](http-api.md), over the link in [pc-link.md](pc-link.md)).
  Either can run alone (`rpi-vision gui`, `rpi-vision serve`) or both together (`rpi-vision gui --http`). Every
  change goes through the service, which publishes it as an event, and a client of the API can take control so that
  the touch screen cannot change settings while a script runs.
- **The preview is made from the raw stream,** not the image signal processor's output: the green pixels of the Bayer
  mosaic, scaled linearly from the black level to the white level (or to the brightest pixel, with *Auto*). Saturated
  pixels are red. What the preview shows is what gets saved.
- **The simulated camera** renders a phase contrast BFP (pupil, annulus, ring) with linear signal, noise and 12-bit
  saturation, so the GUI and the tests run on any computer (`--simulate`).

### Threads

Everything runs in one process, with these threads of the app's own:

- **Main thread: the Qt GUI.** It runs the Qt event loop. A timer calls `MainWindow.refresh()`, which takes the
  latest frame from the service and renders the preview, the statistics and the histogram (`preview.py`) on this
  thread.
- **Camera thread (`rpi-vision-camera`): `CameraService._run`.** It is the only thread that calls the backend,
  except to interrupt it. It waits for frames, applies changes of exposure, gain and sensor mode, and takes the
  frames of a capture. Exposures can last minutes, so waiting for a frame can be interrupted: when the app stops,
  and when the mode, exposure or gain changes during an exposure of a second or more (but not during a capture), the
  service calls `Backend.interrupt()`. The wait then ends within a tenth of a second and the camera restarts with
  the settings in force, so that no front end waits for the end of an exposure.
- **Writer thread (`rpi-vision-writer`):** a one-worker `ThreadPoolExecutor` in the service. It writes the `.npy`
  and `.json` files (`storage.py`), so that a slow SD card does not hold up the camera.
- **HTTP threads, with the API on (`rpi-vision-http`):** one accepts connections, and each connection gets a daemon
  thread of its own (`ThreadingHTTPServer`). A snap waits on the service's condition for a suitable frame; the MJPEG
  stream and the event stream hold their threads for as long as the client stays connected.

The threads share state only through `CameraService`, under one `threading.Condition`:

- **Commands change state, the camera thread acts.** The front ends call `update()` and `request_capture()`,
  which only change that state under the lock; the camera thread applies them on its next frame. Each change is
  appended to a short list of events, which the API's event stream reads; the GUI notices changes from its refresh
  timer.
- **Frames are shared, not copied.** The camera thread publishes each frame as the latest, and the GUI reads it.
  `Frame` is immutable, so no copy is needed: a frozen dataclass whose pixels are a read-only array view and whose
  metadata is a read-only mapping. A capture crops with `dataclasses.replace`, which makes a new frame.
- **One capture at a time.** The camera thread passes a finished burst to the writer and goes back to previewing. A
  new capture is refused while one is pending, running or being written, which bounds memory at 512 MiB of raw
  data.

Picamera2 and libcamera run threads of their own as well, to handle completed requests.

Under the GIL, Python code in one thread can delay the others. NumPy releases the GIL during large array
operations, which keeps the effect small. Still, rendering full-resolution frames (4056x3040) on the GUI thread is
the first place to look if the touch screen feels slow on the Pi.

### Why Python and not Rust

The capture side decides it. Picamera2 is the Raspberry Pi's official, maintained Python library for libcamera, with
raw streams, manual controls, DNG writing and the Raspberry Pi 5's raw formats handled. The Rust bindings
([`libcamera`](https://crates.io/crates/libcamera)) describe themselves as experimental, expect breaking changes, track
libcamera's version closely (the Raspberry Pi ships its own fork), and say nothing about raw capture or DNG; users
report needing their own threading and buffer handling. Slint would make a good touch GUI in Rust, but the camera
layer would be the risky part, and it cannot be tested without the hardware. In Python, Qt (PyQt5 or PyQt6, both
packaged by Raspberry Pi OS) is the GUI toolkit with the best support on the Pi.

