"""Bring the target app back to the front before keyboard input (issue #236).

The CLI posts keys to whichever app has focus. To answer a terminal
confirmation the user brings the terminal forward (cmd-tab or a click), so
after the prompt an approved `type` or `press` would land in the terminal.
The brain records the app in front when a prompt opens and, before the next
keyboard line, activates it again and checks it is frontmost
(`bring_to_front`); if it cannot, the line is refused and nothing is typed.
Activation is asked of AppKit first; `activateWithOptions_` is deprecated
from macOS 14 and may be declined for a process that is not an app with a
main run loop (the CLI), so when the target is not read back in front the
app is opened by its bundle id (`/usr/bin/open -b`) and read back again.

On macOS the frontmost app is read from LaunchServices (`lsappinfo`),
which is always current: NSWorkspace's frontmostApplication is refreshed on
the main run loop, which the CLI does not run, so it can be stale. On
Windows it is the foreground window itself, not its process
(`WindowsFrontApp`). Other platforms have no reader (`make_front_app`
returns None): no target is recorded and keyboard lines go to whichever app
has focus, as before.
"""

from __future__ import annotations

import functools
import re
import subprocess
import sys
import time
from types import SimpleNamespace
from typing import Callable, Protocol

LSAPPINFO = "/usr/bin/lsappinfo"
OPEN = "/usr/bin/open"
# NSApplicationActivateIgnoringOtherApps
ACTIVATE_IGNORING_OTHER_APPS = 1 << 1
# How long the target app has to become frontmost after it is activated.
REFOCUS_TIMEOUT_S = 1.0
REFOCUS_POLL_S = 0.05
_PID = re.compile(r'"pid"\s*=\s*(\d+)')
# A bundle id as `open -b` takes it; anything else (NULL, an option-like
# string) is not passed on.
_BUNDLE = re.compile(r'"CFBundleIdentifier"\s*=\s*"([A-Za-z0-9][A-Za-z0-9.\-]*)"')
_NAME = re.compile(r'"LSDisplayName"\s*=\s*"(.*)"\s*$', re.M)


class FrontApp(Protocol):
    """Ids are opaque to the brain: a process id on macOS, a window handle on
    Windows."""

    def front_pid(self) -> int | None:
        """The frontmost app's id, None if it cannot be read."""

    def activate(self, pid: int) -> bool:
        """Ask for the app with this pid to come to the front."""

    def open_app(self, pid: int) -> bool:
        """Fallback: open the app with this pid by its bundle id."""

    def bundle_id(self, pid: int) -> str | None:
        """The app's bundle id, None if it cannot be read."""

    def app_name(self, pid: int) -> str | None:
        """The app's display name, None if it cannot be read."""


class MacFrontApp:
    def _run(self, *args: str) -> str:
        return subprocess.run([LSAPPINFO, *args], capture_output=True, text=True, timeout=2, check=False).stdout.strip()

    def front_pid(self) -> int | None:
        try:
            asn = self._run("front")
            if not asn:
                return None
            m = _PID.search(self._run("info", "-only", "pid", asn))
        except Exception:
            return None
        return int(m.group(1)) if m else None

    def activate(self, pid: int) -> bool:
        try:
            from AppKit import NSRunningApplication

            app = NSRunningApplication.runningApplicationWithProcessIdentifier_(pid)
            return bool(app is not None and app.activateWithOptions_(ACTIVATE_IGNORING_OTHER_APPS))
        except Exception:
            return False

    def bundle_id(self, pid: int) -> str | None:
        try:
            m = _BUNDLE.search(self._run("info", "-only", "bundleid", f"#{pid}"))
        except Exception:
            return None
        return m.group(1) if m else None

    def app_name(self, pid: int) -> str | None:
        """The display name for a prompt: control characters dropped, at
        most 60 characters."""
        try:
            m = _NAME.search(self._run("info", "-only", "name", f"#{pid}"))
        except Exception:
            return None
        if not m:
            return None
        name = "".join(ch for ch in m.group(1) if ch.isprintable())[:60].strip()
        return name or None

    def open_app(self, pid: int) -> bool:
        """`/usr/bin/open -b <bundle id>`: a fixed argv, no shell. If several
        instances share the bundle id, another may come forward; the caller
        reads the front app back by pid, so that fails closed."""
        bundle = self.bundle_id(pid)
        if bundle is None:
            return False
        try:
            done = subprocess.run([OPEN, "-b", bundle], capture_output=True, text=True, timeout=5, check=False)
        except Exception:
            return False
        return done.returncode == 0


@functools.cache
def _win32() -> SimpleNamespace:
    """user32 and kernel32 with typed signatures, loaded on first use (ctypes,
    no new dependency; nothing is loaded on other platforms)."""
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    user32.GetForegroundWindow.restype = wintypes.HWND
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    user32.IsWindow.argtypes = [wintypes.HWND]
    user32.IsWindowVisible.argtypes = [wintypes.HWND]
    user32.IsIconic.argtypes = [wintypes.HWND]
    user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.SetForegroundWindow.argtypes = [wintypes.HWND]
    user32.AttachThreadInput.argtypes = [wintypes.DWORD, wintypes.DWORD, wintypes.BOOL]
    kernel32.GetCurrentThreadId.restype = wintypes.DWORD
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.QueryFullProcessImageNameW.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.LPWSTR,
        ctypes.POINTER(wintypes.DWORD),
    ]
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    return SimpleNamespace(ctypes=ctypes, wintypes=wintypes, user32=user32, kernel32=kernel32)


SW_RESTORE = 9
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_HWND_BITS = 64


def _window_id(hwnd: int, pid: int) -> int:
    return pid << _HWND_BITS | hwnd


def _split_id(window_id: int) -> tuple[int, int]:
    return window_id & ((1 << _HWND_BITS) - 1), window_id >> _HWND_BITS


class WindowsFrontApp:
    """The foreground window (user32). Its id is the window handle and the
    process that owned it when it was read (`_window_id`): a process can have
    several top-level windows, and the keys must go to the one that was in
    front, never to another; a closed window's handle can be reused by
    another process, which then reads back as a different id. Windows lets
    only the process that owns the foreground, or one attached to its input
    thread, move it: activation attaches to that thread for the call, so no key is
    pressed to unlock it. There is no bundle id to open an app by, so the
    `open_app` fallback fails closed; `bundle_id` is the executable's name."""

    def _pid_of(self, hwnd) -> int | None:
        w = _win32()
        pid = w.wintypes.DWORD()
        w.user32.GetWindowThreadProcessId(hwnd, w.ctypes.byref(pid))
        return pid.value or None

    def front_pid(self) -> int | None:
        try:
            hwnd = _win32().user32.GetForegroundWindow()
            pid = self._pid_of(hwnd) if hwnd else None
        except Exception:
            return None
        return None if pid is None else _window_id(hwnd, pid)

    def activate(self, pid: int) -> bool:
        hwnd, owner = _split_id(pid)
        try:
            w = _win32()
            if not owner or not w.user32.IsWindow(hwnd) or self._pid_of(hwnd) != owner:
                return False
            if not w.user32.IsWindowVisible(hwnd):
                return False
            if w.user32.IsIconic(hwnd):
                w.user32.ShowWindow(hwnd, SW_RESTORE)
            me = w.kernel32.GetCurrentThreadId()
            front = w.user32.GetForegroundWindow()
            theirs = w.user32.GetWindowThreadProcessId(front, None) if front else 0
            attached = bool(theirs) and theirs != me and bool(w.user32.AttachThreadInput(me, theirs, True))
            try:
                return bool(w.user32.SetForegroundWindow(hwnd))
            finally:
                if attached:
                    w.user32.AttachThreadInput(me, theirs, False)
        except Exception:
            return False

    def open_app(self, pid: int) -> bool:
        return False

    def bundle_id(self, pid: int) -> str | None:
        """The executable's file name, lowercased (`notepad.exe`)."""
        owner = _split_id(pid)[1]
        return self._exe_name(owner) if owner else None

    def _exe_name(self, pid: int) -> str | None:
        try:
            w = _win32()
            handle = w.kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
            if not handle:
                return None
            try:
                size = w.wintypes.DWORD(32768)
                buf = w.ctypes.create_unicode_buffer(size.value)
                if not w.kernel32.QueryFullProcessImageNameW(handle, 0, buf, w.ctypes.byref(size)):
                    return None
            finally:
                w.kernel32.CloseHandle(handle)
        except Exception:
            return None
        return buf.value.rsplit("\\", 1)[-1].lower() or None

    def app_name(self, pid: int) -> str | None:
        return None  # the prompt names the app by its executable (bundle_id)


def bring_to_front(
    front: FrontApp,
    pid: int,
    timeout_s: float = REFOCUS_TIMEOUT_S,
    poll_s: float = REFOCUS_POLL_S,
    sleep: Callable[[float], None] = time.sleep,
) -> str | None:
    """Bring `pid` to the front and wait until it is frontmost. Returns how it
    got there ("already", "activate", "open") only once the frontmost app has
    been read back as `pid`; None if it never was (activation declined or not
    obeyed, and the `open -b` fallback did not bring it either)."""
    if front.front_pid() == pid:
        return "already"

    def read_back() -> bool:
        for _ in range(max(1, round(timeout_s / poll_s))):
            sleep(poll_s)
            if front.front_pid() == pid:
                return True
        return False

    if front.activate(pid) and read_back():
        return "activate"
    if front.open_app(pid) and read_back():
        return "open"
    return None


def make_front_app() -> FrontApp | None:
    if sys.platform == "darwin":
        return MacFrontApp()
    return WindowsFrontApp() if sys.platform == "win32" else None
