"""Whether a start has anything to do at all.

Task Scheduler starts the app every few minutes, in case it has died: its own
"restart on failure" watches only a copy the task itself started, not one
started by the installer or by hand - and such a copy, once crashed, would
stay down until the next sign-in. Nearly every one of those starts finds the
app running, or quit by the user, and has to end again at no cost and without
a word.

That is why this is a module of its own, needing nothing but the standard
library: keep_alive.py asks it before it loads the audio and the window.
"""

import ctypes
from ctypes import wintypes
from pathlib import Path

# Held by the running app for as long as its process lives. The installer
# looks for the same name - test_logic.py checks that the two agree.
MUTEX_NAME = "DaKeepSpeakersAlive_single_instance"

# Task Scheduler cannot tell "it crashed" from "I closed it"; the app can.
# Quitting by hand leaves this file behind, and scheduled starts respect it
# until the next sign-in. A start by hand throws it away.
QUIT_MARKER = "quit-by-user.txt"

ERROR_ACCESS_DENIED = 5
_SYNCHRONIZE = 0x00100000
_WTS_CURRENT_SESSION = 0xFFFFFFFF
_WTS_SESSION_INFO_EX = 25

_k32 = ctypes.WinDLL("kernel32", use_last_error=True)
_k32.OpenMutexW.restype = wintypes.HANDLE
_k32.OpenMutexW.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
_k32.CloseHandle.argtypes = [wintypes.HANDLE]


def app_is_running():
    """Does any copy hold the single-instance lock right now?"""
    handle = _k32.OpenMutexW(_SYNCHRONIZE, False, MUTEX_NAME)
    if handle:
        _k32.CloseHandle(handle)
        return True
    # Refused is an answer too: there is something to refuse access to.
    return ctypes.get_last_error() == ERROR_ACCESS_DENIED


class _SESSION(ctypes.Structure):       # WTSINFOEX_LEVEL1_W
    _fields_ = [("SessionId", wintypes.ULONG), ("SessionState", ctypes.c_int),
                ("SessionFlags", wintypes.LONG),
                ("WinStationName", wintypes.WCHAR * 33),
                ("UserName", wintypes.WCHAR * 21),
                ("DomainName", wintypes.WCHAR * 18),
                ("LogonTime", ctypes.c_longlong),
                ("ConnectTime", ctypes.c_longlong),
                ("DisconnectTime", ctypes.c_longlong),
                ("LastInputTime", ctypes.c_longlong),
                ("CurrentTime", ctypes.c_longlong),
                ("Counters", wintypes.DWORD * 6)]


class _SESSION_INFO(ctypes.Structure):  # WTSINFOEXW
    _fields_ = [("Level", wintypes.DWORD), ("Data", _SESSION)]


def signed_in_at():
    """When the user signed in to this Windows session, as a Windows file time
    (100 ns since 1601, UTC), or None when Windows will not say.

    The sign-in and not the time since boot: neither signing out nor "shut
    down" with fast start-up sets that one back to zero, so an app quit in the
    evening would have stayed quit the next morning.
    """
    try:
        wts = ctypes.WinDLL("wtsapi32", use_last_error=True)
        ask = wts.WTSQuerySessionInformationW
        ask.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.c_int,
                        ctypes.POINTER(ctypes.POINTER(_SESSION_INFO)),
                        ctypes.POINTER(wintypes.DWORD)]
        wts.WTSFreeMemory.argtypes = [ctypes.c_void_p]
        wts.WTSFreeMemory.restype = None
        answer = ctypes.POINTER(_SESSION_INFO)()
        size = wintypes.DWORD()
        if not ask(None, _WTS_CURRENT_SESSION, _WTS_SESSION_INFO_EX,
                   ctypes.byref(answer), ctypes.byref(size)):
            return None
        try:
            if (size.value < ctypes.sizeof(_SESSION_INFO)
                    or answer.contents.Level != 1):
                return None
            return answer.contents.Data.LogonTime or None
        finally:
            wts.WTSFreeMemory(answer)
    except OSError:
        # "Do not know", which every caller has to handle anyway - and always
        # in favour of the app running.
        return None


def quit_marker(folder):
    return Path(folder) / QUIT_MARKER


def remember_the_quit(folder):
    """The user closed the app: scheduled starts leave it alone from now on.

    False when Windows would not say when the user signed in: the note is
    there, but no scheduled start will go by it. Raises OSError. The caller
    has a log to write either to.
    """
    since = signed_in_at() or 0
    quit_marker(folder).write_text(
        f"{since}\n"
        "The user quit the app. Task Scheduler does not start it again before\n"
        "the next sign-in to Windows; starting it by hand deletes this file.\n",
        encoding="utf-8")
    return since > 0


def forget_the_quit(folder):
    """The app runs again. Raises OSError, like remember_the_quit()."""
    quit_marker(folder).unlink(missing_ok=True)


def quit_in_this_session(folder):
    """Did the user close the app since they signed in?

    Anything unclear - no file, one that cannot be read, a sign-in time that
    Windows will not give - means no: being started once too often is harmless,
    staying down for good is the fault all this is here to prevent.
    """
    try:
        noted = int(quit_marker(folder).read_text(encoding="utf-8")
                    .splitlines()[0])
    except (OSError, ValueError, IndexError):
        return False
    return noted > 0 and noted == signed_in_at()


def nothing_to_do(folder):
    """Is a scheduled start superfluous?"""
    return app_is_running() or quit_in_this_session(folder)
