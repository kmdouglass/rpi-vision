"""Raw camera capture for lab optical measurements on a Raspberry Pi.

The package is a shared camera library (`backend`, `service`, `preview`, `storage`) with two front ends that use it:
a touch screen GUI (`gui`) and a web server (`web`). Both talk only to a `CameraService`, which owns the camera,
applies manual exposure and gain, and saves raw frames with their metadata.
"""

__version__ = "0.1.0"
