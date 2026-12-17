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
Windows the target is the foreground window itself, not its process
(`WindowsFrontApp`): a process can have several top-level windows (two
Notepad documents), and only the one that was in front may get the keys.
Other platforms have no reader (`make_front_app` returns None): no target
is recorded and keyboard lines go to whichever app has focus, as before.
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
    """The ids it reads and takes are opaque to the brain, which only stores
    and compares them: the process id on macOS, the foreground window's
    handle on Windows (`WindowsFrontApp`)."""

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


class WindowsFrontApp:
    """The foreground window (user32). The id it reads is the window's handle
    (HWND), not its process: a process can have several top-level windows,
    and a target recorded on one of them must never be satisfied by another
    (the same app's second document, or a window left after the target was
    closed). Each handle read is remembered with the process that owned it
    then; `activate` brings back that exact window, only while it still
    exists, is visible and belongs to that process (a closed window's handle
    can be reused), and never another window instead. Windows lets only the
    process that owns the foreground, or one attached to its input thread,
    move it: activation attaches to that thread for the call, so no key is
    pressed to unlock it. There is no bundle id to open an app by, so the
    `open_app` fallback fails closed; `bundle_id` is the executable's name."""

    def __init__(self) -> None:
        # Window handle -> the process that owned it when it was read.
        self._owner: dict[int, int] = {}

    def _pid_of(self, hwnd) -> int | None:
        w = _win32()
        pid = w.wintypes.DWORD()
        w.user32.GetWindowThreadProcessId(hwnd, w.ctypes.byref(pid))
        return pid.value or None

    def front_pid(self) -> int | None:
        """The foreground window's handle, None if there is none or its
        process cannot be read."""
        try:
            hwnd = _win32().user32.GetForegroundWindow()
            pid = self._pid_of(hwnd) if hwnd else None
        except Exception:
            return None
        if pid is None:
            return None
        self._owner[hwnd] = pid
        return hwnd

    def activate(self, pid: int) -> bool:
        """Bring the window `pid` (a handle `front_pid` read) to the front.
        False, and nothing activated, if it was never read, was closed, is
        hidden, or its handle now belongs to another process."""
        hwnd = pid
        try:
            w = _win32()
            owner = self._owner.get(hwnd)
            if owner is None or not w.user32.IsWindow(hwnd) or self._pid_of(hwnd) != owner:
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
        """The executable's file name, lowercased (`notepad.exe`), of the
        process that owned the window `pid` when it was read."""
        owner = self._owner.get(pid)
        return None if owner is None else self._exe_name(owner)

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
    """Bring `pid` (an id `front.front_pid` read) to the front and wait until
    it is frontmost. Returns how it got there ("already", "activate", "open")
    only once the frontmost app has been read back as `pid`; None if it never was (activation declined or not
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
