#!/usr/bin/env python3
"""Render a self-contained animated HTML page to an MP4 video and a PNG still.

The page must expose a global ``window.RECAP`` object:

    RECAP.ready     Promise, resolves when fonts and layout are ready
    RECAP.duration  total animation length in milliseconds
    RECAP.seek(ms)  synchronously renders the page exactly at time ``ms``
    RECAP.shareAt   time in ms of the final "share card" (used for the PNG)

The page is opened with ``?render=1`` (do not autoplay). Every frame is produced
by calling ``RECAP.seek(t)`` and taking a DevTools screenshot, so the output is
deterministic and independent of machine speed.

Only the Python standard library is used. External requirements: a
Chromium-family browser (Chrome, Chromium, Edge, Brave) and, for video,
ffmpeg.

Example:
    python3 render.py recap.html --out recap.mp4 --png share.png
"""

import argparse
import base64
import collections
try:
    import fcntl
except ImportError:      # Windows
    fcntl = None
import glob
import json
import math
import select
import os
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path


class RenderError(Exception):
    """A user-facing error: printed without a traceback."""


# --------------------------------------------------------------------------
# Locating Chrome and ffmpeg
# --------------------------------------------------------------------------

def _playwright_chromium():
    """Find the newest Playwright-downloaded Chromium (full build preferred)."""
    roots = [
        Path.home() / "Library" / "Caches" / "ms-playwright",
        Path.home() / ".cache" / "ms-playwright",
    ]
    local = os.environ.get("LOCALAPPDATA")
    if local:
        roots.append(Path(local) / "ms-playwright")
    pw_env = os.environ.get("PLAYWRIGHT_BROWSERS_PATH")
    if pw_env and pw_env != "0":
        roots.insert(0, Path(pw_env))

    full_patterns = [
        "chromium-*/chrome-mac*/Chromium.app/Contents/MacOS/Chromium",
        "chromium-*/chrome-mac*/Google Chrome for Testing.app/Contents/MacOS/Google Chrome for Testing",
        "chromium-*/chrome-linux*/chrome",
        "chromium-*/chrome-win*/chrome.exe",
    ]
    shell_patterns = [
        "chromium_headless_shell-*/chrome-headless-shell-*/chrome-headless-shell*",
        "chromium_headless_shell-*/chrome-*/headless_shell*",
    ]

    def revision(path):
        for part in Path(path).parts:
            if part.startswith(("chromium-", "chromium_headless_shell-")):
                tail = part.rsplit("-", 1)[-1]
                if tail.isdigit():
                    return int(tail)
        return 0

    for patterns in (full_patterns, shell_patterns):
        found = []
        for root in roots:
            for pat in patterns:
                found.extend(
                    p for p in glob.glob(str(root / pat))
                    if os.path.isfile(p) and os.access(p, os.X_OK)
                )
        if found:
            return max(found, key=revision)
    return None


def find_chrome(explicit=None):
    """Return the path of a Chromium-family browser or raise RenderError."""
    if explicit:
        if os.path.isfile(explicit):
            return explicit
        which = shutil.which(explicit)
        if which:
            return which
        raise RenderError("--chrome: file not found: %s" % explicit)

    env = os.environ.get("CHROME_PATH")
    if env:
        if os.path.isfile(env):
            return env
        which = shutil.which(env)
        if which:
            return which
        raise RenderError("CHROME_PATH points to a missing file: %s" % env)

    candidates = []
    if sys.platform == "darwin":
        apps = [
            "Google Chrome.app/Contents/MacOS/Google Chrome",
            "Chromium.app/Contents/MacOS/Chromium",
            "Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
            "Brave Browser.app/Contents/MacOS/Brave Browser",
        ]
        for base in ("/Applications", str(Path.home() / "Applications")):
            candidates += [os.path.join(base, a) for a in apps]
    elif sys.platform.startswith("win"):
        bases = [os.environ.get(k) for k in
                 ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA")]
        rels = [
            r"Google\Chrome\Application\chrome.exe",
            r"Chromium\Application\chrome.exe",
            r"Microsoft\Edge\Application\msedge.exe",
            r"BraveSoftware\Brave-Browser\Application\brave.exe",
        ]
        for base in bases:
            if base:
                candidates += [os.path.join(base, r) for r in rels]
    else:
        candidates += [
            "/opt/google/chrome/chrome",
            "/opt/google/chrome/google-chrome",
            "/snap/bin/chromium",
            "/usr/bin/google-chrome",
            "/usr/bin/chromium",
            "/usr/bin/chromium-browser",
            "/usr/bin/microsoft-edge",
            "/usr/bin/brave-browser",
        ]
    for c in candidates:
        if os.path.isfile(c):
            return c

    for name in ("google-chrome", "google-chrome-stable", "chromium",
                 "chromium-browser", "microsoft-edge", "brave-browser",
                 "chrome", "msedge", "brave"):
        which = shutil.which(name)
        if which:
            return which

    pw = _playwright_chromium()
    if pw:
        return pw

    raise RenderError(
        "No Chromium-based browser found. Install Google Chrome, Chromium, "
        "Microsoft Edge or Brave, or pass its path with --chrome PATH "
        "(or set the CHROME_PATH environment variable)."
    )


def find_ffmpeg(explicit=None, required=True):
    path = None
    if explicit:
        path = explicit if os.path.isfile(explicit) else shutil.which(explicit)
        if not path:
            raise RenderError("--ffmpeg: file not found: %s" % explicit)
        return path
    path = shutil.which("ffmpeg")
    if path or not required:
        return path
    raise RenderError(
        "ffmpeg was not found, but it is required to write an MP4.\n"
        "Install it with one of:\n"
        "  macOS:   brew install ffmpeg\n"
        "  Linux:   sudo apt install ffmpeg\n"
        "  Windows: winget install ffmpeg\n"
        "or pass its location with --ffmpeg PATH. "
        "(A PNG-only run with --png and no --out does not need ffmpeg.)"
    )


# --------------------------------------------------------------------------
# Minimal WebSocket client (RFC 6455)
# --------------------------------------------------------------------------

class WebSocketClosed(Exception):
    pass


class WebSocket:
    def __init__(self, url, timeout=120.0):
        if not url.startswith("ws://"):
            raise RenderError("Unsupported WebSocket URL: %s" % url)
        rest = url[len("ws://"):]
        hostport, _, path = rest.partition("/")
        path = "/" + path
        host, _, port = hostport.partition(":")
        self.sock = socket.create_connection((host, int(port or 80)), timeout=timeout)
        self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self.sock.settimeout(timeout)
        self._closed = False

        key = base64.b64encode(os.urandom(16)).decode()
        req = (
            "GET %s HTTP/1.1\r\nHost: %s\r\nUpgrade: websocket\r\n"
            "Connection: Upgrade\r\nSec-WebSocket-Key: %s\r\n"
            "Sec-WebSocket-Version: 13\r\n\r\n" % (path, hostport, key)
        )
        self.sock.sendall(req.encode())
        # Read the HTTP response headers byte-wise (tiny) so no frame bytes are consumed.
        head = bytearray()
        while not head.endswith(b"\r\n\r\n"):
            b = self.sock.recv(1)
            if not b:
                raise RenderError("Browser closed the DevTools connection during handshake.")
            head += b
            if len(head) > 16384:
                raise RenderError("Oversized WebSocket handshake response.")
        status = head.split(b"\r\n", 1)[0].decode("latin-1")
        if " 101 " not in status:
            raise RenderError("WebSocket handshake failed: %s" % status)
        # From here on use a buffered reader for efficient bulk reads.
        self.rfile = self.sock.makefile("rb", buffering=1 << 20)

    def _read_exact(self, n):
        buf = bytearray(n)
        view = memoryview(buf)
        got = 0
        while got < n:
            r = self.rfile.readinto(view[got:])
            if not r:
                raise WebSocketClosed("connection closed by browser")
            got += r
        return buf

    def _send_frame(self, opcode, payload):
        header = bytearray([0x80 | opcode])
        n = len(payload)
        if n < 126:
            header.append(0x80 | n)
        elif n < 65536:
            header.append(0x80 | 126)
            header += struct.pack(">H", n)
        else:
            header.append(0x80 | 127)
            header += struct.pack(">Q", n)
        mask = os.urandom(4)
        header += mask
        if n:
            # XOR with the repeated mask as one big integer (fast, no per-byte loop).
            reps = (mask * (n // 4 + 1))[:n]
            masked = (int.from_bytes(payload, "big") ^ int.from_bytes(reps, "big")).to_bytes(n, "big")
        else:
            masked = b""
        self.sock.sendall(bytes(header) + masked)

    def send_text(self, text):
        self._send_frame(0x1, text.encode("utf-8"))

    def settimeout(self, seconds):
        self.sock.settimeout(seconds)

    def recv_message(self):
        """Return the next complete text/binary message as bytes (handles
        fragmentation, ping/pong and close)."""
        message = bytearray()
        while True:
            b1, b2 = self._read_exact(2)
            fin = b1 & 0x80
            opcode = b1 & 0x0F
            length = b2 & 0x7F
            if length == 126:
                length = struct.unpack(">H", self._read_exact(2))[0]
            elif length == 127:
                length = struct.unpack(">Q", self._read_exact(8))[0]
            mask = self._read_exact(4) if b2 & 0x80 else None  # servers do not mask
            payload = self._read_exact(length) if length else bytearray()
            if mask:
                n = len(payload)
                reps = (bytes(mask) * (n // 4 + 1))[:n]
                payload = bytearray(
                    (int.from_bytes(payload, "big") ^ int.from_bytes(reps, "big")).to_bytes(n, "big"))
            if opcode == 0x9:  # ping
                self._send_frame(0xA, bytes(payload))
            elif opcode == 0xA:  # pong
                pass
            elif opcode == 0x8:  # close
                try:
                    self._send_frame(0x8, bytes(payload[:2]))
                except OSError:
                    pass
                self._closed = True
                raise WebSocketClosed("browser closed the DevTools connection")
            else:  # text, binary or continuation
                message += payload
                if fin:
                    return bytes(message)

    def close(self):
        if self._closed:
            return
        self._closed = True
        try:
            self._send_frame(0x8, struct.pack(">H", 1000))
        except OSError:
            pass
        try:
            self.rfile.close()
        except Exception:
            pass
        try:
            self.sock.close()
        except OSError:
            pass


class PipeTransport:
    """DevTools over a private pair of pipes (--remote-debugging-pipe).

    Nothing listens on a network port, so no other user or process on the
    machine can connect to the browser. Messages are JSON, each ended by a
    zero byte.
    """

    def __init__(self, write_fd, read_fd, timeout=120.0):
        self.write_fd, self.read_fd = write_fd, read_fd
        self.timeout = timeout
        self.buffer = bytearray()
        self.scanned = 0
        self._closed = False

    def settimeout(self, seconds):
        self.timeout = seconds

    def send_text(self, text):
        data = memoryview(text.encode("utf-8") + b"\0")
        while data:
            try:
                data = data[os.write(self.write_fd, data):]
            except (BrokenPipeError, OSError) as e:
                raise WebSocketClosed("browser closed the DevTools pipe (%s)" % e)

    def recv_message(self):
        deadline = time.monotonic() + self.timeout
        while True:
            end = self.buffer.find(b"\0", self.scanned)
            if end >= 0:
                message = bytes(self.buffer[:end])
                del self.buffer[:end + 1]
                self.scanned = 0
                return message
            self.scanned = len(self.buffer)
            left = deadline - time.monotonic()
            if left <= 0 or not select.select([self.read_fd], [], [], left)[0]:
                raise socket.timeout("no answer from the browser")
            chunk = os.read(self.read_fd, 1 << 20)
            if not chunk:
                raise WebSocketClosed("browser closed the DevTools pipe")
            self.buffer += chunk

    def close(self):
        if self._closed:
            return
        self._closed = True
        for fd in (self.write_fd, self.read_fd):
            try:
                os.close(fd)
            except OSError:
                pass


# --------------------------------------------------------------------------
# Chrome DevTools Protocol session
# --------------------------------------------------------------------------

class CDP:
    def __init__(self, ws):
        self.ws = ws
        self._id = 0
        self.session = None     # set when talking to a page through the browser connection
        self.events = collections.deque(maxlen=2000)

    def call(self, method, params=None):
        self._id += 1
        my_id = self._id
        message = {"id": my_id, "method": method, "params": params or {}}
        if self.session:
            message["sessionId"] = self.session
        self.ws.send_text(json.dumps(message))
        while True:
            msg = json.loads(self.ws.recv_message())
            if msg.get("id") == my_id:
                if "error" in msg:
                    raise RenderError("DevTools error in %s: %s" % (method, msg["error"].get("message")))
                return msg.get("result", {})
            if "method" in msg:
                self.events.append(msg)

    def wait_event(self, name, timeout):
        deadline = time.monotonic() + timeout
        while True:
            for ev in list(self.events):
                if ev["method"] == name:
                    self.events.remove(ev)
                    return ev
            if time.monotonic() > deadline:
                raise RenderError("Timed out waiting for browser event %s." % name)
            self.ws.settimeout(max(0.1, deadline - time.monotonic()))
            try:
                msg = json.loads(self.ws.recv_message())
            except socket.timeout:
                continue
            finally:
                self.ws.settimeout(120.0)
            if "method" in msg:
                self.events.append(msg)

    def evaluate(self, expression, await_promise=False):
        res = self.call("Runtime.evaluate", {
            "expression": expression,
            "returnByValue": True,
            "awaitPromise": await_promise,
        })
        if "exceptionDetails" in res:
            d = res["exceptionDetails"]
            text = (d.get("exception") or {}).get("description") or d.get("text")
            raise RenderError("Page script error: %s" % text)
        return res.get("result", {}).get("value")


# --------------------------------------------------------------------------
# Browser process
# --------------------------------------------------------------------------

class Browser:
    def __init__(self, chrome, width_css, height_css, scale):
        self.profile = tempfile.mkdtemp(prefix="recap-chrome-")
        self.port = None
        self.transport = None
        # Private pipes wherever the system allows it. On Windows the browser is reached
        # through a port on 127.0.0.1 instead, which other local users could connect to
        # while a render is running.
        use_pipe = os.name == "posix"
        args = [
            chrome,
            "--headless=new",
            "--remote-debugging-pipe" if use_pipe else "--remote-debugging-port=0",
            "--user-data-dir=" + self.profile,
            "--hide-scrollbars",
            "--force-device-scale-factor=%s" % scale,
            "--window-size=%d,%d" % (width_css, height_css),
            "--no-first-run",
            "--no-default-browser-check",
            "--mute-audio",
            "--disable-background-timer-throttling",
            "--disable-renderer-backgrounding",
            "--disable-backgrounding-occluded-windows",
            "--disable-features=Translate",
            "about:blank",
        ]
        if hasattr(os, "geteuid") and os.geteuid() == 0:
            # Chrome refuses to start as root with its sandbox on (the usual case in a
            # container). The only page it loads here is the local recap file.
            sys.stderr.write("note: running as root, so the browser starts without its sandbox.\n")
            args.insert(1, "--no-sandbox")
        to_close = []
        try:
            if use_pipe:
                # The browser reads commands on its descriptor 3 and answers on 4.
                to_browser_r, to_browser_w = os.pipe()
                from_browser_r, from_browser_w = os.pipe()
                # Move the child's ends out of the way so that neither is 3 or 4 already.
                child_r = fcntl.fcntl(to_browser_r, fcntl.F_DUPFD, 10)
                child_w = fcntl.fcntl(from_browser_w, fcntl.F_DUPFD, 10)
                os.close(to_browser_r)
                os.close(from_browser_w)
                to_close = [child_r, child_w]
                self.transport = PipeTransport(to_browser_w, from_browser_r)

                def wire():             # runs in the child, just before the browser starts
                    os.dup2(child_r, 3)
                    os.dup2(child_w, 4)
                    os.close(child_r)
                    os.close(child_w)

                # close_fds must stay off, or descriptors 3 and 4 would be closed again.
                # Python opens its own files non-inheritable, so nothing else leaks.
                self.proc = subprocess.Popen(
                    args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL, preexec_fn=wire, close_fds=False)
            else:
                self.proc = subprocess.Popen(
                    args, stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError as e:
            self.cleanup()
            raise RenderError("Could not start the browser (%s): %s" % (chrome, e))
        finally:
            for fd in to_close:
                try:
                    os.close(fd)
                except OSError:
                    pass
        if not use_pipe:
            try:
                self.port = self._read_port()
            except BaseException:
                self.cleanup()      # do not leave a browser and its profile behind
                raise

    def connect(self):
        """A DevTools session on a page of this browser."""
        if self.transport is None:
            return CDP(WebSocket(self.page_ws_url()))
        cdp = CDP(self.transport)
        try:
            deadline = time.monotonic() + 30
            target = None
            while target is None:
                if self.proc.poll() is not None:
                    raise RenderError(
                        "The browser exited immediately (exit code %s). Try another "
                        "browser with --chrome, or close other instances of it."
                        % self.proc.returncode)
                pages = [t for t in cdp.call("Target.getTargets").get("targetInfos", [])
                         if t.get("type") == "page"]
                if pages:
                    target = pages[0]["targetId"]
                elif time.monotonic() > deadline:
                    target = cdp.call("Target.createTarget", {"url": "about:blank"})["targetId"]
                else:
                    time.sleep(0.05)
            cdp.session = cdp.call("Target.attachToTarget",
                                   {"targetId": target, "flatten": True})["sessionId"]
        except WebSocketClosed:
            raise RenderError("The browser closed before it could be used (exit code %s). Try "
                              "another browser with --chrome." % self.proc.poll())
        return cdp

    def _read_port(self, timeout=30.0):
        path = os.path.join(self.profile, "DevToolsActivePort")
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.proc.poll() is not None:
                raise RenderError(
                    "The browser exited immediately (exit code %s). Try another "
                    "browser with --chrome, or close other instances of it."
                    % self.proc.returncode)
            try:
                with open(path) as f:
                    first = f.readline().strip()
                if first.isdigit():
                    return int(first)
            except OSError:
                pass
            time.sleep(0.05)
        raise RenderError("Timed out waiting for the browser's DevTools port.")

    def page_ws_url(self):
        base = "http://127.0.0.1:%d" % self.port
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            try:
                with urllib.request.urlopen(base + "/json", timeout=5) as r:
                    targets = json.loads(r.read().decode())
                for t in targets:
                    if t.get("type") == "page" and t.get("webSocketDebuggerUrl"):
                        return t["webSocketDebuggerUrl"]
                req = urllib.request.Request(base + "/json/new?about:blank", method="PUT")
                with urllib.request.urlopen(req, timeout=5) as r:
                    t = json.loads(r.read().decode())
                    if t.get("webSocketDebuggerUrl"):
                        return t["webSocketDebuggerUrl"]
            except (urllib.error.URLError, OSError, ValueError):
                pass
            time.sleep(0.1)
        raise RenderError("Could not find a page target in the browser.")

    def cleanup(self):
        if getattr(self, "transport", None) is not None:
            self.transport.close()
        proc = getattr(self, "proc", None)
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    pass
        # Chrome may still be releasing files for a moment (notably on Windows).
        for _ in range(10):
            shutil.rmtree(self.profile, ignore_errors=True)
            if not os.path.exists(self.profile):
                break
            time.sleep(0.2)


# --------------------------------------------------------------------------
# Rendering
# --------------------------------------------------------------------------

def png_size(data):
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return struct.unpack(">II", data[16:24])
    return None


def fmt_time(seconds):
    seconds = int(max(0, seconds))
    return "%d:%02d" % divmod(seconds, 60)


def human_size(n):
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return "%.1f %s" % (n, unit) if unit != "B" else "%d B" % n
        n /= 1024.0


def capture(cdp, fmt):
    params = {"format": fmt, "fromSurface": True, "captureBeyondViewport": False}
    if fmt == "jpeg":
        params["quality"] = 95
    return base64.b64decode(cdp.call("Page.captureScreenshot", params)["data"])


def target_url(src, pace=None):
    if "://" in src:
        url = src
    else:
        p = Path(src)
        if not p.is_file():
            raise RenderError("HTML file not found: %s" % src)
        url = p.resolve().as_uri()
    url += ("&" if "?" in url else "?") + "render=1"
    if pace:
        url += "&pace=%g" % pace
    return url


def start_ffmpeg(ffmpeg, args, out_path, log_path, size, codec):
    w, h = size
    vf = ("scale=trunc(iw/2)*2:trunc(ih/2)*2:flags=lanczos+accurate_rnd+full_chroma_int"
          ":out_color_matrix=bt709:out_range=tv,format=yuv420p")
    cmd = [
        ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
        "-f", "image2pipe", "-framerate", repr(args.fps), "-c:v", codec, "-i", "-",
        "-vf", vf,
        "-c:v", "libx264", "-profile:v", "high", "-preset", "medium",
        "-crf", str(args.quality), "-pix_fmt", "yuv420p",
        "-colorspace", "bt709", "-color_primaries", "bt709", "-color_trc", "bt709",
        "-color_range", "tv",
        "-r", repr(args.fps),
        "-an", "-movflags", "+faststart", out_path,
    ]
    log = open(log_path, "wb")
    try:
        proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=log, stderr=log)
    except OSError as e:
        log.close()
        raise RenderError("Could not start ffmpeg (%s): %s" % (ffmpeg, e))
    return proc, log


def render(args):
    want_video = bool(args.out)
    ffmpeg = find_ffmpeg(args.ffmpeg, required=want_video) if want_video else None
    if not want_video and not args.png:
        raise RenderError("Nothing to do: give --out (MP4) and/or --png.")
    chrome = find_chrome(args.chrome)
    url = target_url(args.html, args.pace)

    if args.scale <= 0 or args.width <= 0 or args.height <= 0 or args.fps <= 0:
        raise RenderError("--width, --height, --scale and --fps must be positive.")
    css_w = args.width / args.scale
    css_h = args.height / args.scale
    if css_w != int(css_w) or css_h != int(css_h):
        raise RenderError("--width and --height must be divisible by --scale "
                          "(got %dx%d at scale %s)." % (args.width, args.height, args.scale))
    css_w, css_h = int(css_w), int(css_h)
    if args.width % 2 or args.height % 2:
        raise RenderError("--width and --height must be even for H.264 yuv420p.")

    out_path = os.path.abspath(args.out) if want_video else None
    png_path = os.path.abspath(args.png) if args.png else None
    for p in (out_path, png_path):
        if p:
            os.makedirs(os.path.dirname(p), exist_ok=True)

    browser = None
    cdp = None
    ff = None
    ff_log = None
    ff_log_path = None
    ok = False
    t_start = time.monotonic()
    try:
        browser = Browser(chrome, css_w, css_h, args.scale)
        cdp = browser.connect()
        cdp.call("Page.enable")
        cdp.call("Runtime.enable")
        cdp.call("Emulation.setDeviceMetricsOverride", {
            "width": css_w, "height": css_h,
            "deviceScaleFactor": args.scale, "mobile": False,
        })
        nav = cdp.call("Page.navigate", {"url": url})
        if nav.get("errorText"):
            raise RenderError("Could not load %s: %s" % (url, nav["errorText"]))
        cdp.wait_event("Page.loadEventFired", 60)

        if cdp.evaluate("typeof window.RECAP === 'object' && window.RECAP !== null") is not True:
            raise RenderError(
                "The page has no window.RECAP object. A renderable page must define "
                "window.RECAP = {ready, duration, seek(ms), shareAt}.")
        cdp.evaluate("Promise.resolve(window.RECAP.ready)", await_promise=True)
        duration = cdp.evaluate("window.RECAP.duration")
        if not isinstance(duration, (int, float)) or duration <= 0:
            raise RenderError("RECAP.duration must be a positive number of milliseconds (got %r)." % duration)
        if cdp.evaluate("typeof window.RECAP.seek") != "function":
            raise RenderError("RECAP.seek must be a function.")

        t0 = args.start if args.start is not None else 0.0
        t1 = args.end if args.end is not None else float(duration)
        t1 = min(t1, float(duration))
        if t0 < 0 or t1 <= t0:
            raise RenderError("Invalid time range: start=%s end=%s (duration %s ms)." % (t0, t1, duration))
        total = max(1, int(math.ceil((t1 - t0) * args.fps / 1000.0 - 1e-9)))

        frame_time = None
        size = None
        if want_video:
            fmt = args.format
            codec = "png" if fmt == "png" else "mjpeg"
            ff_log_path = os.path.join(browser.profile, "ffmpeg.log")  # removed with the profile
            ff, ff_log = start_ffmpeg(ffmpeg, args, out_path, ff_log_path, (args.width, args.height), codec)
            began = time.monotonic()
            for i in range(total):
                t = t0 + i * 1000.0 / args.fps
                cdp.evaluate("window.RECAP.seek(%r)" % t)
                data = capture(cdp, fmt)
                if size is None:
                    size = png_size(data) if fmt == "png" else None
                    if size and size != (args.width, args.height):
                        raise RenderError(
                            "Screenshot is %dx%d but %dx%d was requested; "
                            "the browser did not honour the viewport size." %
                            (size[0], size[1], args.width, args.height))
                try:
                    ff.stdin.write(data)
                except (BrokenPipeError, OSError):
                    ff.wait()
                    ff_log.flush()
                    with open(ff_log_path, "rb") as f:
                        msg = f.read().decode(errors="replace").strip()
                    raise RenderError("ffmpeg stopped unexpectedly:\n%s" % msg)
                done = i + 1
                el = time.monotonic() - began
                eta = el / done * (total - done)
                sys.stderr.write("\rframe %d/%d  (%d%%)  %.0f ms/frame  ~%s left   " %
                                 (done, total, done * 100 // total, el / done * 1000, fmt_time(eta)))
                sys.stderr.flush()
            sys.stderr.write("\n")
            frame_time = (time.monotonic() - began) / total
            ff.stdin.close()
            rc = ff.wait()
            ff_log.close()
            if rc != 0:
                with open(ff_log_path, "rb") as f:
                    msg = f.read().decode(errors="replace").strip()
                raise RenderError("ffmpeg failed (exit code %d):\n%s" % (rc, msg))
            ff = None

        if png_path:
            share = cdp.evaluate("window.RECAP.shareAt")
            if not isinstance(share, (int, float)):
                share = float(duration)
            # A page may offer a cleaner look for a single image (no progress bar).
            cdp.evaluate("typeof window.RECAP.still === 'function' && window.RECAP.still(true)")
            cdp.evaluate("window.RECAP.seek(%r)" % float(share))
            data = capture(cdp, "png")
            with open(png_path, "wb") as f:
                f.write(data)

        ok = True
        parts = []
        if want_video:
            parts.append("%s: %.1fs, %dx%d, %g fps, %d frames, %s (%.0f ms/frame)" % (
                out_path, total / args.fps, args.width, args.height, args.fps, total,
                human_size(os.path.getsize(out_path)), frame_time * 1000))
        if png_path:
            parts.append("%s: %dx%d still at %.0f ms, %s" % (
                png_path, args.width, args.height, share, human_size(os.path.getsize(png_path))))
        sys.stderr.write("Done in %s.\n" % fmt_time(time.monotonic() - t_start))
        for p in parts:
            print(p)
    finally:
        if ff is not None:
            try:
                ff.stdin.close()
            except Exception:
                pass
            try:
                ff.kill()
                ff.wait(timeout=5)
            except Exception:
                pass
        if ff_log is not None:
            try:
                ff_log.close()
            except Exception:
                pass
        if cdp is not None:
            try:
                cdp.ws.close()
            except Exception:
                pass
        if browser is not None:
            browser.cleanup()
        if not ok and out_path and os.path.exists(out_path) and want_video:
            # Do not leave a truncated video behind.
            try:
                os.remove(out_path)
            except OSError:
                pass


def parse_args(argv):
    ap = argparse.ArgumentParser(
        description="Render an animated HTML page (window.RECAP contract) to MP4 and PNG.")
    ap.add_argument("html", help="path (or URL) of the HTML page")
    ap.add_argument("--out", help="output MP4 path")
    ap.add_argument("--png", help="also save a PNG still at RECAP.shareAt")
    ap.add_argument("--fps", type=float, default=30, help="frames per second (default 30)")
    ap.add_argument("--width", type=int, default=1080, help="output width in pixels (default 1080)")
    ap.add_argument("--height", type=int, default=1920, help="output height in pixels (default 1920)")
    ap.add_argument("--scale", type=float, default=2, help="device scale factor (default 2)")
    ap.add_argument("--chrome", help="path to a Chromium-based browser")
    ap.add_argument("--ffmpeg", help="path to ffmpeg")
    ap.add_argument("--start", type=float, help="start time in ms (default 0)")
    ap.add_argument("--end", type=float, help="end time in ms (default: full duration)")
    ap.add_argument("--pace", type=float,
                    help="reading time per card relative to the page's own pace: "
                         "0.6 gives a shorter video, 1.5 a slower one (default 1)")
    ap.add_argument("--quality", type=int, default=18,
                    help="x264 CRF, lower is better (default 18)")
    ap.add_argument("--format", choices=("png", "jpeg"), default="png",
                    help="screenshot format piped to ffmpeg (default png, lossless)")
    return ap.parse_args(argv)


def main(argv=None):
    args = parse_args(sys.argv[1:] if argv is None else argv)
    try:
        render(args)
    except RenderError as e:
        sys.stderr.write("\nError: %s\n" % e)
        return 1
    except WebSocketClosed as e:
        sys.stderr.write("\nError: lost the connection to the browser (%s).\n" % e)
        return 1
    except socket.timeout:
        sys.stderr.write("\nError: the browser did not respond in time "
                         "(does RECAP.ready ever resolve, or does seek() hang?).\n")
        return 1
    except KeyboardInterrupt:
        sys.stderr.write("\nInterrupted.\n")
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main())
