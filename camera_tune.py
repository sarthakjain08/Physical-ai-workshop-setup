#!/usr/bin/env python3
"""
Automatic camera tuning for robot vision (Linux and macOS, any USB/UVC camera).

Uses the camera's UVC controls (Linux: V4L2 through `v4l2-ctl`; macOS: UVC requests over
USB through libusb) and measurements of real frames to make the picture consistent and
detection-friendly:

  * mains-light flicker: detects 50 Hz vs 60 Hz lighting and sets power_line_frequency,
  * exposure: fixed (not auto) and a whole multiple of the flicker period, so there are
    no rolling bands and brightness does not jump when the arm or a hand moves,
  * gain: just enough to reach a mid-grey average brightness without clipping,
  * white balance: fixed if the camera's fixed setting is neutral, otherwise automatic,
  * everything else (saturation, hue, contrast, gamma, sharpness...) back to the
    manufacturer's defaults, which are the most faithful colours.

The result is saved as a profile per camera model and re-applied automatically whenever
the camera is plugged in (see `install`). On macOS a small background helper (a launchd
agent) re-applies it when the camera is plugged in, and again if an app resets it.

Usage:
    python3 camera_tune.py list                 # cameras and whether they have a profile
    python3 camera_tune.py tune [--device /dev/video2]   # tune one or all cameras
    python3 camera_tune.py apply [--device /dev/video2] [--tune-missing]
    python3 camera_tune.py reset [--device /dev/video2]  # back to manufacturer defaults
    python3 camera_tune.py install              # auto-apply on plug-in (Linux: asks for sudo once)

On macOS, devices are named like usb:046d:082d@1-2 (vendor:product@bus-port).

Tuning needs OpenCV + NumPy (and on macOS pyusb + libusb); if they are missing the script
re-runs itself through `uv`.
Close apps that show the camera (Cheese, browser tabs, video calls) before tuning.
"""

import argparse
import glob
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

IS_MAC = sys.platform == "darwin"
CONFIG_DIR = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "camera-tune"
PROFILE_DIR = CONFIG_DIR / "profiles"
TARGET_MEAN = 120           # mid-grey average brightness (0-255)
MAX_EXPOSURE_PERIODS = 3    # longest exposure = 3 flicker periods (~30 ms): limits motion blur
MAX_GAIN_FRACTION = 0.7     # never use the top 30% of the gain range (too noisy)
CAPTURE_SIZE = (1280, 720)
UNIT_NAME = "camera-tune@.service"
LOGIN_UNIT = "camera-tune-login.service"
UDEV_RULE = "/etc/udev/rules.d/70-camera-tune.rules"
UDEV_RULE_TEXT = ('ACTION=="add", SUBSYSTEM=="video4linux", ENV{ID_V4L_CAPABILITIES}=="*:capture:*", '
                  'TAG+="systemd", ENV{SYSTEMD_USER_WANTS}+="camera-tune@%k.service"\n')
MAC_AGENT = "org.physical-ai.camera-tune"
DEPENDENCIES = ["opencv-python-headless", "numpy"] + (["pyusb", "libusb-package"] if IS_MAC else [])


def log(msg):
    print(msg, flush=True)


# ------------------------------------------------------------------ v4l2 helpers
def v4l2(*args, check=True):
    res = subprocess.run(["v4l2-ctl", *args], capture_output=True, text=True)
    if check and res.returncode != 0:
        raise RuntimeError(f"v4l2-ctl {' '.join(args)}: {res.stderr.strip()}")
    return res.stdout


def capture_devices():
    """Video nodes that can capture frames (skips metadata nodes)."""
    if IS_MAC:
        return sorted(uvc_devices())
    devs = []
    for dev in sorted(glob.glob("/dev/video*"), key=lambda d: int(re.sub(r"\D", "", d) or 0)):
        info = v4l2("-d", dev, "--info", check=False)
        m = re.search(r"Device Caps\s*:\s*0x([0-9a-f]+)", info)
        if m and int(m.group(1), 16) & 0x1:  # V4L2_CAP_VIDEO_CAPTURE
            devs.append(dev)
    return devs


def is_builtin(dev):
    """Laptop/monitor cameras report their USB port as 'fixed'; plug-in cameras as 'removable'."""
    if IS_MAC:  # Apple's own cameras (FaceTime HD on Intel Macs, Studio Display) are left alone
        return uvc(dev).vendor == 0x05AC
    try:
        node = Path(os.path.realpath(f"/sys/class/video4linux/{Path(dev).name}/device"))
        return (node.parent / "removable").read_text().strip() == "fixed"
    except OSError:
        return False


def udev_props(dev):
    out = subprocess.run(["udevadm", "info", "-q", "property", "-n", dev],
                         capture_output=True, text=True).stdout
    return dict(line.split("=", 1) for line in out.splitlines() if "=" in line)


def camera_key(dev):
    if IS_MAC:
        return uvc(dev).key
    p = udev_props(dev)
    raw = "{}_{}_{}".format(p.get("ID_VENDOR_ID", "0000"), p.get("ID_MODEL_ID", "0000"),
                            p.get("ID_SERIAL_SHORT") or p.get("ID_SERIAL") or "noserial")
    return re.sub(r"[^A-Za-z0-9_.-]", "_", raw)


def camera_name(dev):
    if IS_MAC:
        return uvc(dev).name
    p = udev_props(dev)
    return p.get("ID_V4L_PRODUCT") or p.get("ID_MODEL") or dev


def read_controls(dev):
    """{name: {type, min, max, default, value, inactive}}"""
    if IS_MAC:
        return uvc(dev).read_controls()
    ctrls = {}
    for line in v4l2("-d", dev, "--list-ctrls").splitlines():
        m = re.match(r"\s*(\w+)\s+0x[0-9a-f]+\s+\((\w+)\)\s*:\s*(.*)", line)
        if not m:
            continue
        name, typ, rest = m.groups()
        c = {"type": typ, "inactive": "inactive" in rest}
        for k in ("min", "max", "default", "value", "step"):
            mm = re.search(rf"\b{k}=(-?\d+)", rest)
            if mm:
                c[k] = int(mm.group(1))
        ctrls[name] = c
    return ctrls


def set_ctrl(dev, **values):
    if IS_MAC:
        uvc(dev).set_controls(values)
        return
    for name, val in values.items():
        v4l2("-d", dev, f"--set-ctrl={name}={int(val)}", check=False)


# Order matters: automatic modes must be switched off before their manual values apply.
APPLY_ORDER = ["power_line_frequency", "white_balance_automatic", "white_balance_temperature",
               "auto_exposure", "exposure_dynamic_framerate", "exposure_time_absolute", "gain"]


def apply_values(dev, values):
    ordered = [k for k in APPLY_ORDER if k in values] + [k for k in values if k not in APPLY_ORDER]
    for k in ordered:
        set_ctrl(dev, **{k: values[k]})


def reset_defaults(dev, ctrls):
    skip = {"exposure_time_absolute", "white_balance_temperature", "focus_absolute"}
    vals = {n: c["default"] for n, c in ctrls.items()
            if "default" in c and n not in skip and c["type"] in ("int", "bool", "menu")}
    apply_values(dev, vals)
    return vals


# ------------------------------------------------------------------ capture
class Camera:
    def __init__(self, dev):
        import cv2  # noqa: PLC0415
        self.cv2 = cv2
        idx = int(re.sub(r"\D", "", dev))
        self.cap = cv2.VideoCapture(idx, cv2.CAP_V4L2)
        if not self.cap.isOpened():
            raise RuntimeError(f"{dev} is busy or cannot be opened. Close apps that use the camera "
                               "(Cheese, browser tabs, video calls) and try again.")
        self.cap.set(cv2.CAP_PROP_FOURCC, cv2.VideoWriter_fourcc(*"MJPG"))
        self.cap.set(cv2.CAP_PROP_FRAME_WIDTH, CAPTURE_SIZE[0])
        self.cap.set(cv2.CAP_PROP_FRAME_HEIGHT, CAPTURE_SIZE[1])
        ok, _ = self.cap.read()
        if not ok:
            self.release()
            raise RuntimeError(f"{dev} opened but returned no picture.")

    def frames(self, n=1, settle=6):
        for _ in range(settle):  # let new control values take effect
            self.cap.read()
        out = []
        for _ in range(n):
            ok, f = self.cap.read()
            if ok:
                out.append(f)
        if not out:
            raise RuntimeError("The camera stopped sending pictures.")
        return out

    def release(self):
        self.cap.release()


class PipeWireCamera:
    """Reads frames through PipeWire when another app (Cheese, a browser...) holds the camera."""

    def __init__(self, dev):
        import cv2  # noqa: PLC0415
        import numpy as np  # noqa: PLC0415
        self.cv2, self.np = cv2, np
        node = self._node_for(dev)
        if node is None or not shutil.which("gst-launch-1.0"):
            raise RuntimeError("busy")
        self.w, self.h = CAPTURE_SIZE
        self.size = self.w * self.h * 3
        self.proc = subprocess.Popen(
            ["gst-launch-1.0", "-q", "pipewiresrc", f"path={node}", "!", "videoconvert", "!",
             "videoscale", "!", f"video/x-raw,format=BGR,width={self.w},height={self.h}", "!",
             "fdsink", "fd=1", "sync=false"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        self.frames(1, settle=2)

    @staticmethod
    def _node_for(dev):
        path = udev_props(dev).get("ID_PATH", "").replace(":", "_")
        try:
            data = json.loads(subprocess.run(["pw-dump"], capture_output=True, text=True).stdout)
        except (OSError, ValueError):
            return None
        for o in data:
            p = (o.get("info") or {}).get("props") or {}
            if p.get("media.class") == "Video/Source" and path and path in str(p.get("node.name", "")):
                return o["id"]
        return None

    def _read(self):
        buf = b""
        while len(buf) < self.size:
            chunk = self.proc.stdout.read(self.size - len(buf))
            if not chunk:
                raise RuntimeError("PipeWire stopped sending pictures.")
            buf += chunk
        return self.np.frombuffer(buf, self.np.uint8).reshape(self.h, self.w, 3).copy()

    def frames(self, n=1, settle=6):
        for _ in range(settle + 2):
            self._read()
        return [self._read() for _ in range(n)]

    def release(self):
        self.proc.kill()
        self.proc.wait()


def open_camera(dev):
    if IS_MAC:
        return MacCamera(dev)
    try:
        return Camera(dev)
    except RuntimeError as direct_error:
        try:
            cam = PipeWireCamera(dev)
            log("    (camera is in use by another app; reading it through PipeWire)")
            return cam
        except Exception:  # noqa: BLE001
            raise direct_error from None


def gray_stats(cam, frame):
    import numpy as np  # noqa: PLC0415
    g = cam.cv2.cvtColor(frame, cam.cv2.COLOR_BGR2GRAY)
    return float(g.mean()), float(np.mean(g >= 250) * 100)


def band_scores(cam, frames):
    """Horizontal flicker bands. Returns (spatial, temporal):
    spatial  = row-brightness detail in each frame (includes the scene itself),
    temporal = how much that detail changes between consecutive frames (scene cancels out;
               50 Hz bands drift between frames at 30 fps, so this is the reliable signal)."""
    import numpy as np  # noqa: PLC0415
    profiles = []
    for f in frames:
        g = cam.cv2.cvtColor(f, cam.cv2.COLOR_BGR2GRAY).astype(np.float32)
        rows = g.mean(axis=1)
        k = max(3, len(rows) // 12) | 1
        profiles.append((rows - np.convolve(rows, np.ones(k) / k, mode="same")) / max(rows.mean(), 1.0))
    edge = len(profiles[0]) // 12
    p = np.array(profiles)[:, edge:-edge]
    return float(np.mean(np.std(p, axis=1))), float(np.mean(np.std(np.diff(p, axis=0), axis=1)))


def colour_ratios(cam, frame):
    """(B/G, R/G) of the brightest 15% of the picture."""
    import numpy as np  # noqa: PLC0415
    g = cam.cv2.cvtColor(frame, cam.cv2.COLOR_BGR2GRAY)
    m = g >= np.percentile(g, 85)
    b, gg, r = (float(frame[:, :, i][m].astype(np.float32).mean()) for i in range(3))
    return b / max(gg, 1.0), r / max(gg, 1.0)


# ------------------------------------------------------------------ macOS: UVC controls over USB
# macOS has no V4L2, so the same controls are reached with standard UVC class requests on the
# camera's control pipe (libusb). Only the pipe is used: the camera stays with macOS's own
# driver, so apps keep working and no administrator rights are needed. Controls get the V4L2
# names used everywhere else in this file, so the tuning steps are shared.
UVC_SET_CUR, UVC_GET_CUR, UVC_GET_MIN, UVC_GET_MAX = 0x01, 0x81, 0x82, 0x83
UVC_GET_RES, UVC_GET_DEF = 0x84, 0x87
# name: (unit, selector, size in bytes, signed, type)   (UVC 1.1, tables A-12 and A-13)
UVC_CONTROLS = {
    "auto_exposure": ("ct", 0x02, 1, False, "menu"),
    "exposure_dynamic_framerate": ("ct", 0x03, 1, False, "bool"),
    "exposure_time_absolute": ("ct", 0x04, 4, False, "int"),  # 100 µs units, as in V4L2
    "backlight_compensation": ("pu", 0x01, 2, False, "int"),
    "brightness": ("pu", 0x02, 2, True, "int"),
    "contrast": ("pu", 0x03, 2, False, "int"),
    "gain": ("pu", 0x04, 2, False, "int"),
    "power_line_frequency": ("pu", 0x05, 1, False, "menu"),  # 0 off, 1 50 Hz, 2 60 Hz, 3 auto
    "hue": ("pu", 0x06, 2, True, "int"),
    "saturation": ("pu", 0x07, 2, False, "int"),
    "sharpness": ("pu", 0x08, 2, False, "int"),
    "gamma": ("pu", 0x09, 2, False, "int"),
    "white_balance_temperature": ("pu", 0x0A, 2, False, "int"),
    "white_balance_automatic": ("pu", 0x0B, 1, False, "bool"),
}
# auto_exposure: V4L2 menu value <-> UVC mode bit (1 manual, 2 auto, 4 shutter prio, 8 aperture prio)
V4L2_TO_UVC_AE = {0: 2, 1: 1, 2: 4, 3: 8}
UVC_TO_V4L2_AE = {v: k for k, v in V4L2_TO_UVC_AE.items()}
_UVC = {}  # device id -> UvcDevice


def usb_backend():
    try:
        import libusb_package  # noqa: PLC0415  (libusb bundled in the wheel)
        return libusb_package.get_libusb1_backend()
    except ImportError:
        import usb.backend.libusb1  # noqa: PLC0415  (a system libusb, e.g. from Homebrew)
        return usb.backend.libusb1.get_backend()


def uvc_units(usbdev):
    """(VideoControl interface number, camera terminal id, processing unit id) or None."""
    try:
        cfg = usbdev[0]
    except Exception:  # noqa: BLE001
        return None
    for intf in cfg:
        if intf.bInterfaceClass != 0x0E or intf.bInterfaceSubClass != 0x01:
            continue
        extra, ct, pu, i = bytes(intf.extra_descriptors or b""), None, None, 0
        while i + 3 <= len(extra) and extra[i] >= 3:
            length, kind, sub = extra[i], extra[i + 1], extra[i + 2]
            if kind == 0x24 and sub == 0x02 and length >= 8 and extra[i + 4:i + 6] == b"\x01\x02":
                ct = extra[i + 3]  # input terminal of type ITT_CAMERA (0x0201)
            elif kind == 0x24 and sub == 0x05 and length >= 4:
                pu = extra[i + 3]
            i += length
        if ct is not None or pu is not None:
            return intf.bInterfaceNumber, ct, pu
    return None


class UvcDevice:
    def __init__(self, usbdev, units):
        self.dev, (self.intf, self.ct, self.pu) = usbdev, units
        self.vendor, self.product = usbdev.idVendor, usbdev.idProduct
        self.address = usbdev.address
        self._strings = None
        self.ae_modes = None  # UVC bitmap of supported auto_exposure modes

    def _string(self, index):
        import usb.util  # noqa: PLC0415
        try:
            return usb.util.get_string(self.dev, index) if index else None
        except Exception:  # noqa: BLE001
            return None

    def _names(self):
        if self._strings is None:
            self._strings = (self._string(self.dev.iProduct), self._string(self.dev.iSerialNumber))
        return self._strings

    @property
    def name(self):
        return self._names()[0] or mac_camera_names().get((self.vendor, self.product)) or "USB camera"

    @property
    def key(self):
        raw = f"{self.vendor:04x}_{self.product:04x}_{self._names()[1] or 'noserial'}"
        return re.sub(r"[^A-Za-z0-9_.-]", "_", raw)

    def _transfer(self, request, name, data=None):
        """One UVC class request to the camera's VideoControl interface (no interface claim)."""
        from array import array  # noqa: PLC0415
        unit, selector, size, _, _ = UVC_CONTROLS[name]
        unit_id = self.ct if unit == "ct" else self.pu
        if unit_id is None:
            raise RuntimeError(f"{name} is not available")
        ctx = self.dev._ctx  # pyusb's own ctrl_transfer would claim the interface, which macOS refuses
        ctx.managed_open()
        index = (unit_id << 8) | self.intf
        if request == UVC_SET_CUR:
            return ctx.backend.ctrl_transfer(ctx.handle, 0x21, request, selector << 8, index,
                                             array("B", data), 1000)
        buf = array("B", bytes(size))
        n = ctx.backend.ctrl_transfer(ctx.handle, 0xA1, request, selector << 8, index, buf, 1000)
        return bytes(buf[:n])

    def get(self, request, name):
        _, _, size, signed, _ = UVC_CONTROLS[name]
        raw = self._transfer(request, name)
        value = int.from_bytes(raw[:size], "little", signed=signed)
        if name == "auto_exposure" and request in (UVC_GET_CUR, UVC_GET_DEF):
            value = UVC_TO_V4L2_AE.get(value, 3)
        return value

    def set(self, name, value):
        _, _, size, signed, _ = UVC_CONTROLS[name]
        if name == "auto_exposure":
            mode = V4L2_TO_UVC_AE.get(int(value), 8)
            supported = self.ae_modes or 0
            if supported and not supported & mode:  # automatic: aperture priority or full auto
                mode = next((m for m in ((8, 2) if mode in (2, 8) else (mode,)) if supported & m), mode)
            value = mode
        self._transfer(UVC_SET_CUR, name, int(value).to_bytes(size, "little", signed=signed))

    def read_controls(self):
        ctrls = {}
        for name, (_, _, _, _, typ) in UVC_CONTROLS.items():
            try:
                c = {"type": typ, "inactive": False, "value": self.get(UVC_GET_CUR, name)}
            except Exception:  # noqa: BLE001  (the camera does not have this control)
                continue
            requests = [("default", UVC_GET_DEF)]
            if typ == "int":
                requests += [("min", UVC_GET_MIN), ("max", UVC_GET_MAX), ("step", UVC_GET_RES)]
            for key, request in requests:
                try:
                    c[key] = self.get(request, name)
                except Exception:  # noqa: BLE001
                    pass
            if typ == "bool":
                c.update(min=0, max=1)
            if name == "auto_exposure":
                try:
                    self.ae_modes = self._transfer(UVC_GET_RES, name)[0]
                except Exception:  # noqa: BLE001
                    self.ae_modes = None
                c.update(min=0, max=3)
            ctrls[name] = c
        return ctrls

    def set_controls(self, values):
        if "auto_exposure" in values and self.ae_modes is None:
            try:
                self.ae_modes = self._transfer(UVC_GET_RES, "auto_exposure")[0]
            except Exception:  # noqa: BLE001
                self.ae_modes = 0
        for name, value in values.items():
            if name in UVC_CONTROLS:
                try:
                    self.set(name, value)
                except Exception:  # noqa: BLE001  (like v4l2-ctl: skip what the camera refuses)
                    pass


def uvc_devices():
    """{device id: UvcDevice} for the UVC cameras on USB right now."""
    import usb.core  # noqa: PLC0415
    found = {}
    for d in usb.core.find(find_all=True, backend=usb_backend()):
        try:
            ports = d.port_numbers
        except Exception:  # noqa: BLE001
            ports = None
        dev_id = (f"usb:{d.idVendor:04x}:{d.idProduct:04x}@{d.bus}-"
                  + (".".join(map(str, ports)) if ports else f"a{d.address}"))
        old = _UVC.get(dev_id)
        if old and old.address == d.address:
            found[dev_id] = old
            continue
        units = uvc_units(d)
        if units:
            found[dev_id] = UvcDevice(d, units)
    _UVC.clear()
    _UVC.update(found)
    return found


def uvc(dev):
    if dev not in _UVC:
        uvc_devices()
    if dev not in _UVC:
        raise RuntimeError(f"camera {dev} not found (unplugged?). See: camera_tune.py list")
    return _UVC[dev]


def mac_cameras():
    """Cameras as AVFoundation (and so OpenCV) sees them: [(name, vendor, product)], in order."""
    try:
        out = subprocess.run(["system_profiler", "SPCameraDataType", "-json"], capture_output=True,
                             text=True, timeout=30).stdout
        items = json.loads(out).get("SPCameraDataType", [])
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return []
    cams = []
    for it in items:
        m = re.search(r"VendorID_(\d+) ProductID_(\d+)", it.get("spcamera_model-id", ""))
        cams.append((it.get("_name", "camera"), int(m.group(1)) if m else None, int(m.group(2)) if m else None))
    return cams


def mac_camera_names():
    return {(v, p): n for n, v, p in mac_cameras() if v is not None}


_PERMISSION_ASKED = []


class MacCamera(Camera):
    """Frames through AVFoundation. OpenCV only knows cameras by number, so the number that
    belongs to this USB camera is confirmed by changing its brightness and watching the picture."""

    def __init__(self, dev):  # noqa: PLR0912
        import cv2  # noqa: PLC0415
        self.cv2, self.cap = cv2, None
        u = uvc(dev)
        cams = mac_cameras()
        same_model = [i for i, (_, v, p) in enumerate(cams) if (v, p) == (u.vendor, u.product)]
        others = [i for i in range(len(cams) or 4) if i not in same_model]
        for idx in same_model + others:
            cap = self._open(idx)
            if cap is None:
                continue
            match = self._responds(dev, cap)
            if match or (match is None and len(same_model) == 1 and idx == same_model[0]):
                self.cap = cap
                return
            cap.release()
        raise RuntimeError(f"{dev} could not be opened. Close apps that use the camera (Photo Booth, "
                           "FaceTime, browser tabs, video calls). If macOS asked about camera access, allow it "
                           "in System Settings > Privacy & Security > Camera (for Terminal), then try again.")

    def _open(self, idx):
        """Open camera number idx. The very first open may wait (~30 s) while macOS asks the
        user whether Terminal may use the camera; later ones try once."""
        cv2 = self.cv2
        first = not _PERMISSION_ASKED
        _PERMISSION_ASKED.append(True)
        for attempt in range(16 if first else 1):
            cap = cv2.VideoCapture(idx, cv2.CAP_AVFOUNDATION)
            if cap.isOpened():
                cap.set(cv2.CAP_PROP_FRAME_WIDTH, CAPTURE_SIZE[0])
                cap.set(cv2.CAP_PROP_FRAME_HEIGHT, CAPTURE_SIZE[1])
                for _ in range(10):
                    if cap.read()[0]:
                        return cap
                    time.sleep(0.2)
            cap.release()
            if first and attempt == 0:
                log("    If macOS asks whether Terminal may use the camera, click OK / Allow.")
            if first:
                time.sleep(2)
        return None

    def _responds(self, dev, cap):
        """True/False: does the picture react to this camera's brightness? None: cannot tell."""
        b = read_controls(dev).get("brightness")
        if not b or "min" not in b or "max" not in b or b["max"] <= b["min"]:
            return None
        self.cap = cap
        try:
            set_ctrl(dev, brightness=b["min"])
            low = gray_stats(self, self.frames(1, settle=8)[0])[0]
            set_ctrl(dev, brightness=b["max"])
            high = gray_stats(self, self.frames(1, settle=8)[0])[0]
        except RuntimeError:
            return False
        finally:
            set_ctrl(dev, brightness=b["value"])
            self.cap = None
        return high - low > 15


# ------------------------------------------------------------------ tuning steps
def guess_mains_hz():
    """Fallback when the lights do not flicker measurably: guess from the time zone."""
    tz = os.environ.get("TZ", "")
    if not tz:
        try:
            tz = os.path.realpath("/etc/localtime").split("zoneinfo/")[-1]
        except OSError:
            tz = ""
    fifty_in_americas = ("Argentina", "Santiago", "Montevideo", "Asuncion", "La_Paz", "Punta_Arenas")
    if tz.startswith("America/") and not any(x in tz for x in fifty_in_americas):
        return 60
    if tz in ("Asia/Taipei", "Asia/Seoul", "Asia/Manila", "Asia/Riyadh", "Pacific/Honolulu", "Pacific/Guam"):
        return 60
    return 50


def exposure_for(hz, periods=1):
    """exposure_time_absolute is in 100 µs units; one flicker period is 1/(2*hz) s."""
    return round(periods * 10000 / (2 * hz))


def detect_flicker(dev, cam, ctrls):
    """50 Hz or 60 Hz mains lighting?

    Exposures of exactly one flicker period (10 ms for 50 Hz, 8.33 ms for 60 Hz) cancel the
    flicker; a very short exposure shows it strongly. 50 Hz bands drift between frames at
    30 fps (temporal score); 60 Hz bands stand still at 30 fps, so they show up as extra
    row detail (spatial score) at the short exposure.
    """
    gain = ctrls.get("gain")
    exp_min = ctrls["exposure_time_absolute"]["min"]

    def scores(exp, gain_fraction):
        set_ctrl(dev, exposure_time_absolute=max(exp, exp_min))
        if gain:
            set_ctrl(dev, gain=int(gain["min"] + gain_fraction * (gain["max"] - gain["min"])))
        return band_scores(cam, cam.frames(10))

    s50, t50 = scores(exposure_for(50), 0.25)   # 10 ms: no 50 Hz flicker
    s60, t60 = scores(exposure_for(60), 0.30)   # 8.33 ms: no 60 Hz flicker
    ss, ts = scores(20, 0.70)                   # 2 ms: any flicker shows
    if ts > 3 * t50 and t60 > 1.5 * t50 and ts > 0.006:
        log(f"    lights flicker at 50 Hz (band drift {t50:.4f} at 10 ms vs {t60:.4f} at 8.3 ms)")
        return 50
    if ss > 1.3 * s60 and ss - s60 > 0.004:
        log(f"    lights flicker at 60 Hz (bands {ss:.4f} at 2 ms vs {s60:.4f} at 8.3 ms)")
        return 60
    hz = guess_mains_hz()
    log(f"    no measurable light flicker; using {hz} Hz for this region")
    return hz


def tune_exposure(dev, cam, ctrls, hz):
    exp_c, gain_c = ctrls["exposure_time_absolute"], ctrls.get("gain")
    gmin = gain_c["min"] if gain_c else 0
    gmax = int(gmin + MAX_GAIN_FRACTION * (gain_c["max"] - gmin)) if gain_c else 0

    def measure(exp, gain):
        set_ctrl(dev, exposure_time_absolute=exp, **({"gain": gain} if gain_c else {}))
        return gray_stats(cam, cam.frames(1)[0])

    # 1) shortest flicker-safe exposure that gets close to the target without gain
    exp = exposure_for(hz, 1)
    for k in range(1, MAX_EXPOSURE_PERIODS + 1):
        exp = min(exposure_for(hz, k), exp_c["max"])
        mean, _ = measure(exp, gmin)
        if mean >= 0.8 * TARGET_MEAN:
            break
    # 2) very bright scene: go below one period (flicker matters little in strong light)
    if mean > 1.3 * TARGET_MEAN and exp == exposure_for(hz, 1):
        lo, hi = exp_c["min"], exp
        for _ in range(7):
            mid = (lo + hi) // 2
            mean, _ = measure(mid, gmin)
            lo, hi = (mid, hi) if mean < TARGET_MEAN else (lo, mid)
        exp = hi
    # 3) fine-tune with gain
    gain = gmin
    if gain_c and mean < TARGET_MEAN:
        lo, hi = gmin, gmax
        for _ in range(7):
            mid = (lo + hi) // 2
            mean, _ = measure(exp, mid)
            lo, hi = (mid, hi) if mean < TARGET_MEAN else (lo, mid)
        gain = hi
    mean, clipped = measure(exp, gain)
    if clipped > 2.0 and gain_c and gain > gmin:  # protect highlights
        gain = max(gmin, int(gain * 0.8))
        mean, clipped = measure(exp, gain)
    log(f"    exposure {exp / 10:.1f} ms, gain {gain}: brightness {mean:.0f}/255, clipped {clipped:.1f}%")
    return exp, gain, mean


def camera_auto_is_better(dev, cam, manual_mean):
    """Some cheap cameras (often small wrist cameras) barely respond to manual exposure and gain.
    If manual settings cannot reach a good brightness, try the camera's own automatic exposure
    and keep whichever is closer to the target. Leaves the camera in the chosen mode."""
    if manual_mean >= 0.8 * TARGET_MEAN:
        return False
    manual = {k: read_controls(dev)[k]["value"] for k in ("exposure_time_absolute", "gain")
              if k in read_controls(dev)}
    set_ctrl(dev, auto_exposure=3)
    time.sleep(1.5)
    auto_mean, clipped = gray_stats(cam, cam.frames(1, settle=30)[0])
    if abs(auto_mean - TARGET_MEAN) < abs(manual_mean - TARGET_MEAN):
        log(f"    this camera's manual exposure is too weak (best {manual_mean:.0f}/255); "
            f"using its automatic exposure instead: brightness {auto_mean:.0f}/255, clipped {clipped:.1f}%")
        return True
    set_ctrl(dev, auto_exposure=1, **manual)
    return False


def tune_white_balance(dev, cam, ctrls):
    """Keep automatic white balance unless a fixed setting reproduces its colours.

    The camera's own automatic white balance is the reference. A fixed setting is only
    used if it matches that reference within 5% (fixed is steadier when the scene changes);
    many cheap webcams have no fixed setting that matches, so they stay automatic.
    """
    if "white_balance_automatic" not in ctrls:
        return {}
    set_ctrl(dev, white_balance_automatic=1)
    time.sleep(2)
    ref = colour_ratios(cam, cam.frames(1, settle=20)[0])
    temp_c = ctrls.get("white_balance_temperature")
    best = None
    if temp_c:
        set_ctrl(dev, white_balance_automatic=0)
        lo, hi = max(temp_c["min"], 2800), min(temp_c["max"], 6500)
        for t in range(lo, hi + 1, 300):
            set_ctrl(dev, white_balance_temperature=t)
            r = colour_ratios(cam, cam.frames(1, settle=8)[0])
            dist = abs(r[0] - ref[0]) + abs(r[1] - ref[1])
            if best is None or dist < best[1]:
                best = (t, dist)
    if best and best[1] < 0.05:
        log(f"    white balance fixed at {best[0]} K (matches automatic within {best[1] * 100:.0f}%)")
        set_ctrl(dev, white_balance_temperature=best[0])
        return {"white_balance_automatic": 0, "white_balance_temperature": best[0]}
    log("    white balance automatic" + (f" (closest fixed setting differs by {best[1] * 100:.0f}%)" if best else ""))
    set_ctrl(dev, white_balance_automatic=1)
    return {"white_balance_automatic": 1}


TUNING_MARKER = CONFIG_DIR / ".tuning-active"


def mark_tuning(active):
    """While a camera is being measured, the macOS background helper must not re-apply settings."""
    if active:
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        TUNING_MARKER.write_text(str(os.getpid()))
    else:
        TUNING_MARKER.unlink(missing_ok=True)


def tune(dev):
    log(f"\n==> Tuning {camera_name(dev)} ({dev})")
    mark_tuning(True)
    try:
        return _tune(dev)
    finally:
        mark_tuning(False)


def _tune(dev):
    ctrls = read_controls(dev)
    values = reset_defaults(dev, ctrls)
    cam = open_camera(dev)
    try:
        hz = 50
        if "power_line_frequency" in ctrls:
            manual = "auto_exposure" in ctrls and "exposure_time_absolute" in ctrls
            if manual:
                set_ctrl(dev, auto_exposure=1)
                if "exposure_dynamic_framerate" in ctrls:
                    set_ctrl(dev, exposure_dynamic_framerate=0)
                hz = detect_flicker(dev, cam, ctrls)
            else:
                hz = guess_mains_hz()
            values["power_line_frequency"] = 1 if hz == 50 else 2
            set_ctrl(dev, power_line_frequency=values["power_line_frequency"])
        if "auto_exposure" in ctrls and "exposure_time_absolute" in ctrls:
            values["auto_exposure"] = 1
            set_ctrl(dev, auto_exposure=1)
            if "exposure_dynamic_framerate" in ctrls:
                values["exposure_dynamic_framerate"] = 0
            exp, gain, mean = tune_exposure(dev, cam, ctrls, hz)
            if camera_auto_is_better(dev, cam, mean):
                values["auto_exposure"] = 3
                values.pop("exposure_dynamic_framerate", None)
            else:
                values["exposure_time_absolute"] = exp
                if "gain" in ctrls:
                    values["gain"] = gain
        else:
            log("    camera has no manual exposure; leaving exposure automatic")
        values.update(tune_white_balance(dev, cam, ctrls))
    finally:
        cam.release()
    apply_values(dev, values)
    profile = {"camera": camera_name(dev), "key": camera_key(dev), "mains_hz": hz,
               "tuned_at": time.strftime("%Y-%m-%d %H:%M:%S"), "controls": values}
    PROFILE_DIR.mkdir(parents=True, exist_ok=True)
    path = PROFILE_DIR / f"{profile['key']}.json"
    path.write_text(json.dumps(profile, indent=2) + "\n")
    log(f"    [OK] tuned and saved: {path}")
    return profile


# ------------------------------------------------------------------ commands
def uv_command():
    """`uv run` with OpenCV + NumPy (+ pyusb and libusb on macOS), ready to run a Python script."""
    uv = shutil.which("uv") or str(Path.home() / ".local/bin/uv")
    if not Path(uv).exists():
        return None
    cmd = [uv, "run", "--quiet", "--no-project", "--python", "3.12"]
    for dep in DEPENDENCIES:
        cmd += ["--with", dep]
    return cmd + ["python"]


def ensure_cv():
    """Re-run through uv with OpenCV + NumPy (+ USB access on macOS) when they are not importable."""
    modules = "cv2, numpy" + (", usb, libusb_package" if IS_MAC else "")
    probe = subprocess.run([sys.executable, "-c", f"import {modules}"], capture_output=True)
    if probe.returncode == 0:
        return
    if os.environ.get("CAMERA_TUNE_UV"):
        sys.exit("OpenCV could not be loaded even through uv.")
    uv = uv_command()
    if not uv:
        sys.exit("Tuning needs OpenCV. Install uv (https://docs.astral.sh/uv/) or: pip install "
                 + " ".join(DEPENDENCIES))
    env = dict(os.environ, CAMERA_TUNE_UV="1")
    sys.exit(subprocess.run(uv + [os.path.abspath(__file__)] + sys.argv[1:], env=env).returncode)


def selected(args, include_builtin=True):
    if args.device:
        return [args.device]
    devs = [d for d in capture_devices() if include_builtin or not is_builtin(d)]
    if not devs:
        log("No cameras found." if include_builtin else "No plug-in cameras found (built-in cameras are skipped).")
    return devs


def cmd_list(args):
    for dev in capture_devices():
        prof = PROFILE_DIR / f"{camera_key(dev)}.json"
        kind = "built-in" if is_builtin(dev) else "plug-in"
        log(f"{dev}  [{kind}]  {camera_name(dev)}  profile: {'yes' if prof.exists() else 'no'}")


def cmd_tune(args):
    ensure_cv()
    failed = 0
    for dev in selected(args, include_builtin=False):
        try:
            tune(dev)
        except Exception as e:  # noqa: BLE001
            failed += 1
            log(f"    [PROBLEM] {dev}: {e}")
    return 1 if failed else 0


def setup_running(markers=(".setup-active",)):
    """setup.py (or a tuning run) is handling cameras right now."""
    for name in markers:
        try:
            if time.time() - (CONFIG_DIR / name).stat().st_mtime < 15 * 60:
                return True
        except OSError:
            pass
    return False


def cmd_apply(args):
    rc = 0
    if setup_running():
        args.tune_missing = args.adapt = False
    if args.adapt:
        ensure_cv()  # re-runs this command through uv if OpenCV is missing, so do it first
    for dev in selected(args):
        prof = PROFILE_DIR / f"{camera_key(dev)}.json"
        if prof.exists():
            profile = json.loads(prof.read_text())
            apply_values(dev, profile["controls"])
            log(f"{dev}: applied {prof.name}")
            if args.adapt and not is_builtin(dev):
                ensure_cv()
                try:
                    adapt_brightness(dev, profile, prof)
                except Exception as e:  # noqa: BLE001
                    log(f"{dev}: could not check brightness: {e}")
        elif args.tune_missing and (args.device and not is_builtin(dev)):
            time.sleep(2)  # let the camera finish starting up
            ensure_cv()
            try:
                tune(dev)
            except Exception as e:  # noqa: BLE001
                rc = 1
                log(f"{dev}: could not tune: {e}")
        else:
            log(f"{dev}: no profile yet (run: camera_tune.py tune --device {dev})")
    return rc


def adapt_brightness(dev, profile, prof_path):
    """Lighting changes during the day: re-adjust exposure/gain if the picture is now too dark or
    too bright. Flicker frequency and colour settings from the profile are kept."""
    ctrls = read_controls(dev)
    if "exposure_time_absolute" not in ctrls or profile["controls"].get("auto_exposure") != 1:
        return
    time.sleep(1)  # let a freshly plugged camera start up
    mark_tuning(True)
    try:
        _adapt_brightness(dev, profile, prof_path, ctrls)
    finally:
        mark_tuning(False)


def _adapt_brightness(dev, profile, prof_path, ctrls):
    cam = open_camera(dev)
    try:
        mean, _ = gray_stats(cam, cam.frames(1, settle=10)[0])
        if 0.8 * TARGET_MEAN <= mean <= 1.25 * TARGET_MEAN:
            log(f"{dev}: brightness {mean:.0f}/255 is fine")
            return
        log(f"{dev}: brightness {mean:.0f}/255 is off (lighting changed); re-adjusting exposure")
        exp, gain, mean = tune_exposure(dev, cam, ctrls, profile.get("mains_hz", 50))
        if camera_auto_is_better(dev, cam, mean):
            for k in ("exposure_time_absolute", "gain", "exposure_dynamic_framerate"):
                profile["controls"].pop(k, None)
            profile["controls"]["auto_exposure"] = 3
            profile["adjusted_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
            prof_path.write_text(json.dumps(profile, indent=2) + "\n")
            return
    finally:
        cam.release()
    profile["controls"]["exposure_time_absolute"] = exp
    if "gain" in ctrls:
        profile["controls"]["gain"] = gain
    profile["adjusted_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
    prof_path.write_text(json.dumps(profile, indent=2) + "\n")


def cmd_reset(args):
    for dev in selected(args):
        reset_defaults(dev, read_controls(dev))
        set_ctrl(dev, auto_exposure=3, white_balance_automatic=1)
        log(f"{dev}: manufacturer defaults restored")
    return 0


def admin_prefix():
    """How to run a command as root: already root, cached/terminal sudo, or the desktop's password dialog."""
    if os.geteuid() == 0:
        return []
    if shutil.which("sudo") and subprocess.run(["sudo", "-n", "true"], capture_output=True).returncode == 0:
        return ["sudo"]
    if sys.stdin.isatty() and shutil.which("sudo"):
        return ["sudo"]
    if shutil.which("pkexec") and (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
        return ["pkexec"]
    return None


def profile_drifted(dev, controls):
    """Did something (macOS, or an app opening the camera) change the tuned exposure or colour?"""
    keys = [k for k in ("auto_exposure", "exposure_time_absolute", "gain", "white_balance_automatic")
            if k in controls]
    try:
        current = read_controls(dev)
    except Exception:  # noqa: BLE001
        return False
    return any(k in current and current[k]["value"] != controls[k] for k in keys)


def cmd_watch(args):
    """macOS background helper (launchd agent): apply the saved tuning whenever a tuned camera is
    plugged in, and again if an app or macOS resets it. Only reads USB, so it is light."""
    checked = {}
    while True:
        if setup_running((".setup-active", TUNING_MARKER.name)):
            time.sleep(3)
            continue
        try:
            devs = capture_devices()
        except Exception as e:  # noqa: BLE001
            log(f"could not list cameras: {e}")
            devs = []
        for dev in devs:
            if time.time() - checked.get(dev, 0) < 5:
                continue
            new = dev not in checked
            checked[dev] = time.time()
            try:
                prof = PROFILE_DIR / f"{camera_key(dev)}.json"
                if not prof.exists():
                    continue
                controls = json.loads(prof.read_text())["controls"]
                if new or profile_drifted(dev, controls):
                    apply_values(dev, controls)
                    log(f"{time.strftime('%H:%M:%S')} {dev}: applied {prof.name}"
                        + ("" if new else " (it had been changed)"))
            except Exception as e:  # noqa: BLE001
                log(f"{dev}: {e}")
        for dev in [d for d in checked if d not in devs]:
            del checked[dev]
        time.sleep(3)


def mac_install(args):
    """launchd agent that runs `watch` from login onwards (no administrator rights needed)."""
    uv = uv_command()
    if not uv:
        log("uv is needed for automatic camera tuning (https://docs.astral.sh/uv/).")
        return 1
    import plistlib  # noqa: PLC0415
    agents = Path.home() / "Library" / "LaunchAgents"
    agents.mkdir(parents=True, exist_ok=True)
    plist = agents / f"{MAC_AGENT}.plist"
    logs = Path.home() / "Library" / "Logs" / "camera-tune.log"
    plist.write_bytes(plistlib.dumps({
        "Label": MAC_AGENT,
        "ProgramArguments": uv + [str(Path(__file__).resolve()), "watch"],
        "EnvironmentVariables": {"CAMERA_TUNE_UV": "1",
                                 "PATH": f"{Path(uv[0]).parent}:/usr/local/bin:/usr/bin:/bin"},
        "RunAtLoad": True, "KeepAlive": True, "ThrottleInterval": 30, "ProcessType": "Background",
        "StandardOutPath": str(logs), "StandardErrorPath": str(logs),
    }))
    domain = f"gui/{os.getuid()}"
    subprocess.run(["launchctl", "bootout", domain, str(plist)], capture_output=True)
    res = subprocess.run(["launchctl", "bootstrap", domain, str(plist)], capture_output=True, text=True)
    if res.returncode != 0:
        log(f"Could not start the background helper: {res.stderr.strip()}")
        return 1
    log("Camera tuning will be applied automatically when a camera is plugged in and at login.")
    return 0


def cmd_install(args):
    """Apply profiles automatically on plug-in and at login (user service + one udev rule)."""
    if IS_MAC:
        return mac_install(args)
    script = Path(__file__).resolve()
    units = Path.home() / ".config/systemd/user"
    units.mkdir(parents=True, exist_ok=True)
    path_env = f"{Path.home() / '.local/bin'}:/usr/local/bin:/usr/bin:/bin"
    (units / UNIT_NAME).write_text(
        "[Unit]\nDescription=Apply camera tuning to /dev/%I\n\n"
        "[Service]\nType=oneshot\n"
        f"Environment=PATH={path_env}\n"
        f"ExecStart=/usr/bin/python3 {script} apply --device /dev/%I --tune-missing --adapt\n")
    (units / LOGIN_UNIT).write_text(
        "[Unit]\nDescription=Apply camera tuning at login\n\n"
        "[Service]\nType=oneshot\n"
        f"Environment=PATH={path_env}\n"
        f"ExecStart=/usr/bin/python3 {script} apply --adapt\n\n"
        "[Install]\nWantedBy=default.target\n")
    subprocess.run(["systemctl", "--user", "daemon-reload"], check=False)
    subprocess.run(["systemctl", "--user", "enable", LOGIN_UNIT], check=False, capture_output=True)
    rule = UDEV_RULE_TEXT
    current = Path(UDEV_RULE).read_text() if Path(UDEV_RULE).exists() else ""
    if current != rule and not args.no_rule:
        log("Adding a system rule so cameras are tuned when plugged in (may ask for your password)...")
        sudo = admin_prefix()
        if sudo is None:
            log(f"Could not get administrator rights to write {UDEV_RULE}. Run this command in a terminal.")
            return 1
        # One elevated call, so the password is asked only once.
        res = subprocess.run(sudo + ["sh", "-c", f"cat > {UDEV_RULE} && udevadm control --reload-rules"],
                             input=rule, text=True)
        if res.returncode != 0:
            log(f"Could not write {UDEV_RULE}. Run this command again in a terminal.")
            return 1
    log("Camera tuning will be applied automatically when a camera is plugged in and at login.")
    return 0


def main():
    ap = argparse.ArgumentParser(description="Tune USB cameras for robot vision (Linux and macOS).")
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("list", "tune", "apply", "reset", "install", "rule", "watch"):
        p = sub.add_parser(name)
        if name in ("tune", "apply", "reset"):
            p.add_argument("--device", help="e.g. /dev/video2 (default: all cameras)")
        if name == "install":
            p.add_argument("--no-rule", action="store_true",
                           help="only the per-user part (the system rule is added separately)")
        if name == "apply":
            p.add_argument("--tune-missing", action="store_true", help="tune cameras without a profile")
            p.add_argument("--adapt", action="store_true",
                           help="re-adjust exposure if the lighting changed since tuning")
    args = ap.parse_args()
    if not (sys.platform.startswith("linux") or IS_MAC):
        sys.exit("Camera tuning works on Linux and macOS only.")
    if args.cmd == "rule":  # the udev rule text, for setup.py's single administrator step
        sys.stdout.write("" if IS_MAC else UDEV_RULE_TEXT)
        return 0
    if IS_MAC:
        if args.cmd != "install":
            ensure_cv()  # USB access (pyusb + libusb) comes from the same uv environment
    elif args.cmd == "watch":
        sys.exit("watch is the macOS background helper; Linux uses udev and systemd (see install).")
    elif not shutil.which("v4l2-ctl"):
        sys.exit("v4l2-ctl is missing. Install it with:  sudo apt install v4l-utils")
    return {"list": cmd_list, "tune": cmd_tune, "apply": cmd_apply, "reset": cmd_reset,
            "install": cmd_install, "watch": cmd_watch}[args.cmd](args)


if __name__ == "__main__":
    sys.exit(main())
