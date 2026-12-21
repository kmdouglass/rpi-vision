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
            touch screen GUI (gui.py, PyQt)        web server (web.py, stdlib http.server + Pillow)
                          \                           /
                           CameraService (service.py)  <- the only owner of the camera; thread-safe
                          /            |             \
      preview.py (green channel,   storage.py (.npy,    backend.py (protocol)
      stats, histogram)            DNG, JSON)              |-- picamera.py  (Picamera2 / libcamera)
                                                           |-- simulated.py (synthetic BFP, no hardware)
```

- **One process owns the camera.** libcamera lets only one process open it, so the GUI and the web server are two
  front ends on one `CameraService` in the same process (`rpi-vision gui --web 8080`), or the web server runs alone
  without a display (`rpi-vision web`).
- **The preview is made from the raw stream,** not the image signal processor's output: the green pixels of the Bayer
  mosaic, scaled linearly from the black level to the white level (or to the brightest pixel, with *Auto*). Saturated
  pixels are red. What the preview shows is what gets saved.
- **The simulated camera** renders a phase contrast BFP (pupil, annulus, ring) with linear signal, noise and 12-bit
  saturation, so the GUI, the web server and the tests run on any computer (`--simulate`).

### Why Python and not Rust

The capture side decides it. Picamera2 is the Raspberry Pi's official, maintained Python library for libcamera, with
raw streams, manual controls, DNG writing and the Raspberry Pi 5's raw formats handled. The Rust bindings
([`libcamera`](https://crates.io/crates/libcamera)) describe themselves as experimental, expect breaking changes, track
libcamera's version closely (the Raspberry Pi ships its own fork), and say nothing about raw capture or DNG; users
report needing their own threading and buffer handling. Slint would make a good touch GUI in Rust, but the camera
layer would be the risky part, and it cannot be tested without the hardware. In Python, Qt (PyQt5 or PyQt6, both
packaged by Raspberry Pi OS) is the GUI toolkit with the best support on the Pi.

