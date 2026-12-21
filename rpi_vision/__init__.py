"""Raw camera capture for lab optical measurements on a Raspberry Pi.

The package is a camera library (`backend`, `service`, `preview`, `storage`) and a touch screen GUI (`gui`) that
uses it. The GUI talks only to a `CameraService`, which owns the camera, applies manual exposure and gain, and saves
raw frames with their metadata.
"""

__version__ = "0.1.0"
