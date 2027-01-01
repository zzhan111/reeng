"""The scheduled scripts: what goes wrong has to end up in their logs and exit codes, because they run without a
console."""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import proactive_digest as digest


class _FakeWin32Fn:
    def __init__(self, impl):
        self.impl, self.restype, self.argtypes = impl, None, None

    def __call__(self, *args):
        return self.impl(*args)


class Win32SignatureTests(unittest.TestCase):
    """64-bit handles only survive ctypes when every call declares pointer-wide types (win32 is faked here)."""

    def test_the_foreground_window_lookup_declares_pointer_wide_handles(self) -> None:
        import ctypes
        from ctypes import wintypes as w

        import proactive_meeting_watcher as watcher

        hwnd, hproc, closed = 0x1_0000_0010, 0x1_0000_0004, []

        def set_text(_h, buf, _n):
            buf.value = 'Weekly sync'
            return 11

        def set_pid(_h, pid):
            pid._obj.value = 42
            return 1

        def set_image(_h, _flags, buf, _size):
            buf.value = 'C:/Apps/meeting.exe'
            return 1

        user32 = SimpleNamespace(
            GetForegroundWindow=_FakeWin32Fn(lambda: hwnd),
            GetWindowTextLengthW=_FakeWin32Fn(lambda h: 11 if h == hwnd else 0),
            GetWindowTextW=_FakeWin32Fn(set_text),
            GetWindowThreadProcessId=_FakeWin32Fn(set_pid),
        )
        kernel32 = SimpleNamespace(
            OpenProcess=_FakeWin32Fn(lambda *_: hproc),
            QueryFullProcessImageNameW=_FakeWin32Fn(set_image),
            CloseHandle=_FakeWin32Fn(lambda h: closed.append(h) or 1),
        )
        with (
            mock.patch.object(watcher.sys, 'platform', 'win32'),
            mock.patch.object(ctypes, 'windll', SimpleNamespace(user32=user32, kernel32=kernel32), create=True),
        ):
            self.assertEqual(watcher.get_win_foreground_window(), ('meeting.exe', 'Weekly sync'))
        self.assertEqual(closed, [hproc])
        declared = {
            name: (fn.restype, len(fn.argtypes))
            for lib in (user32, kernel32)
            for name, fn in vars(lib).items()
            if isinstance(fn, _FakeWin32Fn)
        }
        self.assertEqual(declared, {
            'GetForegroundWindow': (w.HWND, 0), 'GetWindowTextLengthW': (ctypes.c_int, 1),
            'GetWindowTextW': (ctypes.c_int, 3), 'GetWindowThreadProcessId': (w.DWORD, 2),
            'OpenProcess': (w.HANDLE, 3), 'QueryFullProcessImageNameW': (w.BOOL, 4), 'CloseHandle': (w.BOOL, 1),
        })
        self.assertIs(user32.GetForegroundWindow.restype, ctypes.c_void_p)   # pointer-wide, not a 32-bit int

    def test_lowering_the_priority_declares_the_process_handle(self) -> None:
        import ctypes
        from ctypes import wintypes as w

        sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', '..', 'core'))
        from semantic import worker

        handle, seen = 0x1_0000_0008, []
        kernel32 = SimpleNamespace(
            GetCurrentProcess=_FakeWin32Fn(lambda: handle),
            SetPriorityClass=_FakeWin32Fn(lambda h, c: seen.append((h, c)) or 1),
        )
        with (
            mock.patch.object(worker.os, 'name', 'nt'),
            mock.patch.object(ctypes, 'windll', SimpleNamespace(kernel32=kernel32), create=True),
        ):
            self.assertTrue(worker.set_below_normal_priority())
        self.assertEqual(seen, [(handle, 0x4000)])
        self.assertEqual((kernel32.GetCurrentProcess.restype, kernel32.GetCurrentProcess.argtypes), (w.HANDLE, []))
        self.assertEqual(
            (kernel32.SetPriorityClass.restype, kernel32.SetPriorityClass.argtypes), (w.BOOL, [w.HANDLE, w.DWORD])
        )


class ProactiveDigestTests(unittest.TestCase):
    def test_a_database_that_cannot_be_opened_is_logged(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            log = os.path.join(tmp, 'proactive.log')
            with (
                mock.patch.object(digest, 'LOG_PATH', log),
                mock.patch.object(digest, 'CONFIG_JSON', os.path.join(tmp, 'none.json')),
                mock.patch.object(digest.ri, 'CONFIG_PATH', os.path.join(tmp, 'config.json')),
                mock.patch.object(digest.ri, 'db', side_effect=sqlite3.OperationalError('database is locked')),
            ):
                self.assertEqual(digest.main(['evening']), 1)
            with open(log, encoding='utf-8') as f:
                entry = json.loads(f.read().split(' ', 1)[1])
            self.assertEqual((entry['ok'], entry['error']), (False, 'database is locked'))

    def test_watcher_and_gateway_stop_when_the_database_is_missing(self) -> None:
        # A data directory without reeng.db (REENG_DATA pointing at the wrong place) must not look like a healthy
        # gateway or an idle watcher: both exit non-zero and say why in their logs, and no database appears.
        here = os.path.dirname(os.path.abspath(__file__))
        with tempfile.TemporaryDirectory() as data:
            with open(os.path.join(data, 'mcp_gateway.json'), 'w', encoding='utf-8') as f:
                json.dump({'mcp_token': 'a' * 64, 'port': 0}, f)
            env = {**os.environ, 'REENG_DATA': data}
            for script, log in (('proactive_meeting_watcher.py', 'proactive_watcher.log'),
                                ('mcp_gateway.py', 'mcp_gateway.log')):
                r = subprocess.run([sys.executable, os.path.join(here, script), '--once'], env=env,
                                   capture_output=True, text=True, timeout=60)
                self.assertNotEqual(r.returncode, 0, script)
                with open(os.path.join(data, 'logs', log), encoding='utf-8') as f:
                    last = json.loads(f.read().strip().splitlines()[-1].split(' ', 1)[1])
                self.assertFalse(last['ok'], script)
                self.assertIn('database not found', last['error'], script)
            self.assertFalse(os.path.exists(os.path.join(data, 'reeng.db')))


if __name__ == '__main__':
    unittest.main()
