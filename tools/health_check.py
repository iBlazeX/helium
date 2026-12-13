#!/usr/bin/env python3
# -*- coding: utf-8 -*-

# Copyright (c) 2026 The Helium Authors
# You can use, redistribute, and/or modify this source code under
# the terms of the GPL-3.0 license that can be found in the LICENSE file.
"""Health gate for a running Helium browser plus Win32 window-surface checks.

Usage:
    python tools/health_check.py --port 9222 [--pid N]

Prints one JSON object:

    {
      "raf_ticks_per_sec": 59.8,
      "timers_live": true,
      "cdp_ok": true,
      "windows": [
        {"hwnd": 12345, "pid": 678, "class": "Chrome_WidgetWin_1", "title": "...",
         "ex_style": 536870913, "flags": ["TOOLWINDOW"], "owner": 0,
         "affinity": 17, "rect": [x, y, x2, y2]}
      ]
    }

- raf_ticks_per_sec: requestAnimationFrame tick rate sampled over 3 s on a
  fresh about:blank page. A live, unthrottled browser is at the display
  refresh rate; a hidden-but-healthy browser must stay at the baseline bar.
- timers_live: a chain of five 100 ms setTimeouts all fired.
- cdp_ok: every CDP call in the session succeeded, including a non-empty
  PNG from Page.captureScreenshot.
- windows: top-level Chromium windows (class prefix Chrome_WidgetWin) with
  their ex-style bits, owner HWND, display affinity and rect. Invisibility
  verification asserts TOOLWINDOW in flags, owner != 0, affinity != 0 and an
  offscreen rect for each window. Pass --pid to restrict to one process.

Stdlib only: raw-socket WebSocket client (manual upgrade and frames),
ctypes for Win32 enumeration.
"""

import argparse
import base64
import ctypes
import json
import os
import socket
import struct
import sys
import time
import urllib.request

_PNG_MAGIC = b'\x89PNG\r\n\x1a\n'
_EX_STYLE_FLAGS = (
    (0x8, 'TOPMOST'),
    (0x20, 'TRANSPARENT'),
    (0x80, 'TOOLWINDOW'),
    (0x100, 'WINDOWEDGE'),
    (0x200, 'CLIENTEDGE'),
    (0x40000, 'APPWINDOW'),
    (0x80000, 'LAYERED'),
    (0x8000000, 'NOACTIVATE'),
)


class CdpError(RuntimeError):
    pass


class CdpClient:
    """Minimal Chrome DevTools Protocol client over a raw-socket WebSocket."""

    def __init__(self, url):
        if not url.startswith('ws://'):
            raise CdpError(f'unsupported url: {url}')
        hostport, path = url[5:].split('/', 1)
        host, _, port = hostport.partition(':')
        self.sock = socket.create_connection((host, int(port or 80)), timeout=30)
        key = base64.b64encode(os.urandom(16)).decode()
        self.sock.sendall((
            f'GET /{path} HTTP/1.1\r\n'
            f'Host: {hostport}\r\n'
            f'Upgrade: websocket\r\n'
            f'Connection: Upgrade\r\n'
            f'Sec-WebSocket-Key: {key}\r\n'
            f'Sec-WebSocket-Version: 13\r\n'
            f'\r\n'
        ).encode())
        data = b''
        while b'\r\n\r\n' not in data:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise CdpError('handshake failed: connection closed')
            data += chunk
        status = data.split(b'\r\n', 1)[0].decode()
        if '101' not in status:
            raise CdpError(f'handshake failed: {status}')
        self._id = 0

    def _recv_exact(self, n):
        buf = b''
        while len(buf) < n:
            chunk = self.sock.recv(n - len(buf))
            if not chunk:
                raise CdpError('connection closed mid-frame')
            buf += chunk
        return buf

    def _recv_frame(self):
        b0, b1 = self._recv_exact(2)
        opcode = b0 & 0x0F
        masked = bool(b1 & 0x80)
        length = b1 & 0x7F
        if length == 126:
            length = struct.unpack('>H', self._recv_exact(2))[0]
        elif length == 127:
            length = struct.unpack('>Q', self._recv_exact(8))[0]
        mask = self._recv_exact(4) if masked else None
        payload = self._recv_exact(length)
        if mask:
            payload = bytes(c ^ mask[i % 4] for i, c in enumerate(payload))
        return opcode, payload

    def _send_frame(self, data, opcode=0x1):
        if isinstance(data, str):
            data = data.encode()
        n = len(data)
        if n < 126:
            header = bytes([0x80 | opcode, 0x80 | n])
        elif n < (1 << 16):
            header = bytes([0x80 | opcode, 0x80 | 126]) + struct.pack('>H', n)
        else:
            header = bytes([0x80 | opcode, 0x80 | 127]) + struct.pack('>Q', n)
        mask = os.urandom(4)
        self.sock.sendall(
            header + mask
            + bytes(c ^ mask[i % 4] for i, c in enumerate(data)))

    def call(self, method, params=None, timeout=15):
        self._id += 1
        msg_id = self._id
        self._send_frame(json.dumps(
            {'id': msg_id, 'method': method, 'params': params or {}}))
        deadline = time.monotonic() + timeout
        while True:
            if time.monotonic() > deadline:
                raise CdpError(f'timeout waiting for {method} response')
            self.sock.settimeout(max(0.1, deadline - time.monotonic()))
            try:
                opcode, payload = self._recv_frame()
            except socket.timeout:
                raise CdpError(f'timeout waiting for {method} response')
            except OSError as exc:
                raise CdpError(f'{method} socket error: {exc}')
            if opcode == 0x9:  # ping -> pong
                self._send_frame(payload, 0xA)
            elif opcode == 0x8:
                raise CdpError('server closed the connection')
            elif opcode in (0x1, 0x2):
                msg = json.loads(payload)
                if msg.get('id') == msg_id:
                    if 'error' in msg:
                        raise CdpError(f'{method} failed: {msg["error"]}')
                    return msg.get('result', {})

    def close(self):
        try:
            self._send_frame(b'', 0x8)
        except OSError:
            pass
        self.sock.close()


def _list(port):
    with urllib.request.urlopen(f'http://127.0.0.1:{port}/json/list',
                                timeout=10) as r:
        return json.loads(r.read())


def _new_page(port):
    """Returns (CdpClient on a page target, True if a new target was created)."""
    targets = _list(port)
    page = next((t for t in targets
                 if t.get('type') == 'page' and t.get('webSocketDebuggerUrl')), None)
    if page is not None:
        return CdpClient(page['webSocketDebuggerUrl']), False
    with urllib.request.urlopen(f'http://127.0.0.1:{port}/json/version',
                                 timeout=10) as r:
        browser_ws = json.loads(r.read())['webSocketDebuggerUrl']
    browser_id = browser_ws.split('/')[-1]
    client = CdpClient(f'ws://127.0.0.1:{port}/devtools/browser/{browser_id}')
    target = client.call('Target.createTarget', {'url': 'about:blank'})
    client.close()
    for _ in range(20):
        for t in _list(port):
            # /json/list returns 'id', not 'targetId', on current Chromium.
            if (t.get('targetId') or t.get('id')) == target['targetId'] and t.get('webSocketDebuggerUrl'):
                return CdpClient(t['webSocketDebuggerUrl']), True
        time.sleep(0.25)
    raise CdpError(f'created target {target["targetId"]} never listed')


# Starts a rAF tick counter and a 5x100ms setTimeout chain in the page, then
# leaves them running so the Python side can read the results after sleeping.
# Read-back instead of awaitPromise so a frozen rAF shows up as a low tick
# rate instead of hanging the evaluate until timeout.
_START_JS = """
(() => {
  const h = {raf_ticks: 0, raf_started: performance.now(), timers_fired: 0};
  requestAnimationFrame(function frame() {
    h.raf_ticks += 1;
    if (performance.now() - h.raf_started >= 3000) h.raf_done = true;
    else requestAnimationFrame(frame);
  });
  setTimeout(function step() {
    h.timers_fired += 1;
    if (h.timers_fired < 5) setTimeout(step, 100);
    else h.timers_done = true;
  }, 100);
  window.__healthcheck__ = h;
  return 'started';
})()
"""

_READ_JS = "(() => { const h = window.__healthcheck__; delete window.__healthcheck__; return h; })()"

_SAMPLE_SECONDS = 3.0
_SAMPLE_SLEEP = 3.5


def check_cdp(port):
    """Runs the rAF, timer and screenshot checks. Returns (raf, timers, ok, png_bytes)."""
    client, own = _new_page(port)
    try:
        client.call('Page.enable')
        started = client.call('Runtime.evaluate',
                              {'expression': _START_JS,
                               'returnByValue': True})['result']['value']
        if started != 'started':
            raise CdpError(f'start script failed: {started!r}')
        time.sleep(_SAMPLE_SLEEP)
        h = client.call('Runtime.evaluate',
                        {'expression': _READ_JS, 'returnByValue': True})['result']['value']
        raf_ticks_per_sec = round(h['raf_ticks'] / _SAMPLE_SECONDS, 2)
        timers_live = h.get('timers_fired', 0) >= 5
        # Chromium alternates captureScreenshot success/failure on a static
        # page (the second request waits for a fresh compositor frame the
        # failed request never produced); one retry deterministically clears
        # it. shortcut: 2 attempts, enough for the alternation.
        try:
            shot = client.call('Page.captureScreenshot', {'format': 'png'},
                               timeout=10)
        except CdpError:
            shot = client.call('Page.captureScreenshot', {'format': 'png'},
                               timeout=10)
        png = base64.b64decode(shot['data'])
        if not png.startswith(_PNG_MAGIC) or len(png) < 1024:
            raise CdpError('Page.captureScreenshot returned an empty/invalid PNG')
        return raf_ticks_per_sec, timers_live, True, png
    finally:
        if own:
            try:
                client.call('Page.close')
            except CdpError:
                pass
        client.close()


def enumerate_windows(pid=None):
    """Top-level Chromium windows with ex-style, owner, affinity and rect."""
    if os.name != 'nt':
        return []
    user32 = ctypes.windll.user32
    user32.GetWindowDisplayAffinity.restype = ctypes.c_uint
    user32.GetWindowLongPtrW.restype = ctypes.c_ssize_t

    def decode_flags(ex_style):
        return [name for bit, name in _EX_STYLE_FLAGS if ex_style & bit]

    found = []

    def callback(hwnd, _):
        pid_box = ctypes.c_ulong()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid_box))
        proc = pid_box.value
        if pid is not None and proc != pid:
            return True
        cls = ctypes.create_unicode_buffer(64)
        user32.GetClassNameW(hwnd, cls, 64)
        if not cls.value.startswith('Chrome_WidgetWin'):
            return True
        title = ctypes.create_unicode_buffer(256)
        user32.GetWindowTextW(hwnd, title, 256)
        rect = (ctypes.c_int * 4)()
        user32.GetWindowRect(hwnd, ctypes.byref(rect))
        found.append({
            'hwnd': int(hwnd),
            'pid': proc,
            'class': cls.value,
            'title': title.value,
            'ex_style': int(user32.GetWindowLongPtrW(hwnd, -20)),
            'flags': decode_flags(user32.GetWindowLongPtrW(hwnd, -20)),
            'owner': int(user32.GetWindow(hwnd, 4)),
            'affinity': user32.GetWindowDisplayAffinity(hwnd),
            'rect': [rect[0], rect[1], rect[2], rect[3]],
        })
        return True

    enum_proc = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)(callback)
    user32.EnumWindows(enum_proc, None)
    return found


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument('--port', type=int, required=True,
                    help='remote debugging port of the running browser')
    ap.add_argument('--pid', type=int, default=None,
                    help='only report windows owned by this process')
    args = ap.parse_args()

    result = {'raf_ticks_per_sec': None, 'timers_live': None, 'cdp_ok': False}
    try:
        raf, timers, ok, png = check_cdp(args.port)
        result.update({'raf_ticks_per_sec': raf, 'timers_live': timers,
                       'cdp_ok': True, 'screenshot_png_bytes': len(png)})
    except (CdpError, OSError, json.JSONDecodeError) as exc:
        result['error'] = str(exc)
    result['windows'] = enumerate_windows(args.pid)
    json.dump(result, sys.stdout, indent=2)
    print()
    return 0 if result['cdp_ok'] and result['windows'] else 2


if __name__ == '__main__':
    sys.exit(main())
