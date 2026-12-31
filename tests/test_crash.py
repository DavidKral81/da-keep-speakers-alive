"""Test that every way the packaged app can die ends up in its log - once.

Runs a COPY of the built program (installer\\_build\\dist) from a fresh
temp folder, with APPDATA redirected there too, so neither the installed app
nor its log or settings are touched. The copy is started with
--crash <main|tk|thread|native|none>, which only works together with
--no-dialog and --quit-after; in that mode it skips the check for a running
instance, so a second tray icon shows up for a few seconds.

native really crashes the process below Python: Windows writes an
"Application Error" record of it and may keep a crash report in
C:\\ProgramData\\Microsoft\\Windows\\WER. The next start must copy both the
faulthandler trace and that record into the log. Where Windows records no
crash of any program (a Python crashed on purpose proves it), the checks that
need the record are listed as NOT CHECKED instead of failing. The copies start
with the default error mode, whatever mode the shell running this test has.

Run:  .venv\\Scripts\\python.exe tests\\test_crash.py
      (after installer\\build_installer.ps1; without the built program the
      test says SKIPPED and ends with 2, so it cannot pass by not running)
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from xml.sax.saxutils import escape as xml_escape

for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(errors="replace")
    except (AttributeError, OSError, ValueError):
        pass        # not a real stream - only prettier console text is lost

ROOT = Path(__file__).resolve().parent.parent
BUILT = ROOT / "installer" / "_build" / "dist" / "DaKeepSpeakersAlive"
# --built <folder>: run against another build - the way to prove this test
# fails on a build that was broken on purpose.
if "--built" in sys.argv:
    BUILT = Path(sys.argv[sys.argv.index("--built") + 1])
APP = "Da Keep Speakers Alive"
FAILED = []
NOT_CHECKED = []
# CREATE_DEFAULT_ERROR_MODE. A process passes its error mode on to the ones it
# starts, and some shells and editors run with "report no crashes" - Windows
# would then record nothing about a copy started from them.
DEFAULT_ERROR_MODE = 0x04000000


def check(name, condition, detail=""):
    print(f"  {'ok  ' if condition else 'FAIL'}  {name}"
          + (f"   {detail}" if detail and not condition else ""))
    if not condition:
        FAILED.append(name)


def not_checked(name, why):
    print(f"  NOT CHECKED  {name}   {why}")
    NOT_CHECKED.append(name)


def end_the_session(pid, wait=20):
    """Tell the hidden window of this one process that the user signs out.

    The very messages Windows sends, to nobody else: the installed app has a
    window of the same class. Returns the answer to "may Windows end?", or
    None when the window never showed up.
    """
    import ctypes
    from ctypes import wintypes
    u32 = ctypes.WinDLL("user32")
    u32.FindWindowExW.restype = wintypes.HWND
    u32.FindWindowExW.argtypes = [wintypes.HWND, wintypes.HWND,
                                  wintypes.LPCWSTR, wintypes.LPCWSTR]
    u32.GetWindowThreadProcessId.argtypes = [wintypes.HWND,
                                             ctypes.POINTER(wintypes.DWORD)]
    u32.SendMessageTimeoutW.argtypes = [
        wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM,
        wintypes.UINT, wintypes.UINT, ctypes.POINTER(ctypes.c_size_t)]
    until = time.monotonic() + wait
    while time.monotonic() < until:
        hwnd = None
        while True:
            hwnd = u32.FindWindowExW(None, hwnd,
                                     "DaKeepSpeakersAliveSessionEnd", None)
            if not hwnd:
                break
            owner = wintypes.DWORD()
            u32.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
            if owner.value == pid:
                answer, _ = ctypes.c_size_t(), ctypes.c_size_t()
                logoff = 0x80000000 - (1 << 32)
                u32.SendMessageTimeoutW(hwnd, 0x0011, 0, logoff, 0, 5000,
                                        ctypes.byref(answer))
                u32.SendMessageTimeoutW(hwnd, 0x0016, 1, logoff, 0, 5000,
                                        ctypes.byref(_))
                return answer.value
        time.sleep(0.2)
    return None


def windows_of(pid):
    """Titles of the visible top-level windows the process has open."""
    import ctypes
    from ctypes import wintypes
    user32 = ctypes.windll.user32
    titles = []

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def each(hwnd, _):
        owner = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
        if owner.value == pid and user32.IsWindowVisible(hwnd):
            buffer = ctypes.create_unicode_buffer(256)
            user32.GetWindowTextW(hwnd, buffer, 256)
            titles.append(buffer.value)
        return True

    user32.EnumWindows(each, 0)
    return titles


def run(exe, env, *args, limit=40):
    """Start the copy, wait for it to end.

    A message box from the packaged build ("Unhandled exception in script")
    is a FAIL the moment it shows up, and the copy is killed right away: it
    would otherwise wait for someone to close it - and if someone at the
    computer did, the run would look as if it had ended on its own.
    """
    process = subprocess.Popen([str(exe), *args], env=env,
                               creationflags=DEFAULT_ERROR_MODE)
    try:
        until = time.monotonic() + limit
        while time.monotonic() < until:
            if process.poll() is not None:
                return process.returncode
            boxes = [t for t in windows_of(process.pid)
                     if "Unhandled exception" in t or t == "Error"]
            if boxes:
                check(f"{' '.join(args)} shows no message box", False, boxes)
                return None
            time.sleep(0.2)
        check(f"{' '.join(args)} ends on its own", False,
              f"killed after {limit} s")
        return None
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=10)


def crash_a_python():
    """Crash a Python of our own the same way. Returns (its path, its pid)."""
    # Not sys.executable: in a virtual environment that only starts another
    # process, and the one that crashes would have a pid nobody told us.
    python = getattr(sys, "_base_executable", None) or sys.executable
    process = subprocess.Popen(
        [python, "-I", "-c",
         "import ctypes; ctypes.c_int.from_address(0).value"],
        stderr=subprocess.DEVNULL, creationflags=DEFAULT_ERROR_MODE)
    code = process.wait(timeout=30)
    if code != 0xC0000005:
        raise RuntimeError(f"the control crash ended with {code:#x}")
    return python, process.pid


def windows_records_crashes(exe, wait=40):
    """True: Windows recorded the crash of this copy. False: it did not,
    although it recorded one of another program. None: it records nobody's,
    so nothing can be said about the app.
    """
    if windows_has_record(exe, wait=10):
        return True
    python, pid = crash_a_python()
    if windows_has_record(exe, wait=wait - 10):
        return True
    return False if windows_has_record(python, wait=2, pid=pid) else None


def windows_has_record(exe, wait, pid=None):
    """Wait until Windows has written its crash record of this program - and,
    with a pid, of that one process."""
    query = ("*[System[Provider[@Name='Application Error'] and (EventID=1000)"
             " and TimeCreated[timediff(@SystemTime) <= 600000]] and "
             f"EventData[Data[@Name='AppName']='{Path(exe).name}'"
             + (f" and Data[@Name='ProcessId']='{pid:#x}'" if pid else "")
             + "]]")
    until = time.monotonic() + wait
    while time.monotonic() < until:
        try:
            done = subprocess.run(["wevtutil", "qe", "Application",
                                   "/q:" + query, "/f:xml", "/rd:true",
                                   "/c:20", "/uni:true"], capture_output=True,
                                  timeout=20, creationflags=0x08000000)
        except subprocess.TimeoutExpired:
            continue
        # The path as it stands in XML (& and < escaped).
        if done.returncode == 0 and (xml_escape(str(exe)) if pid is None
                                     else "<Event") in \
                done.stdout.decode("utf-16", "replace"):
            return True
        time.sleep(1)
    return False


def main():
    print("Crashes of the packaged app reach its log")
    if not (BUILT / "DaKeepSpeakersAlive.exe").exists():
        print(f"SKIPPED - no built program in {BUILT}; run "
              "installer\\build_installer.ps1 first")
        return 2

    real_log = Path(os.environ["APPDATA"]) / APP / "keep_alive.log"

    def real_marks():
        """Lines only a test copy writes, counted in the installed app's log."""
        if not real_log.exists():
            return 0
        text = real_log.read_text(encoding="utf-8", errors="replace")
        return sum(text.count(mark) for mark in
                   ("Test run (--crash", "Unhandled error",
                    "crashed below Python", "Windows recorded a crash"))

    real_before = real_marks()

    # A new folder every run: Windows keeps the crash records of earlier runs,
    # and a record of THIS path is what the app is supposed to report.
    work = Path(tempfile.mkdtemp(prefix="dksa-crash-test-"))
    try:
        program = work / "program"
        shutil.copytree(BUILT, program)
        exe = program / "DaKeepSpeakersAlive.exe"
        profile = work / "AppData"
        data = profile / APP
        data.mkdir(parents=True)
        # Switched off: the copy must not send pulses to the user's speakers.
        (data / "config.json").write_text(json.dumps(
            {"active": False, "log": True, "language": "en"}),
            encoding="utf-8")
        env = dict(os.environ, APPDATA=str(profile))
        log = data / "keep_alive.log"

        def written():
            return log.read_text(encoding="utf-8") if log.exists() else ""

        test = ("--no-dialog", "--quit-after")

        print("an unknown --crash value is ignored")
        code = run(exe, env, "--crash", "bogus", *test, "3")
        text = written()
        check("it ends normally", code == 0, code)
        check("and crashes nothing", "Test run" not in text
              and "Unhandled error" not in text, text)
        # The normal way, really: either it ran (Start ... Ended) or it met
        # the single-instance check, which test mode skips - so either line
        # proves the value did not switch test mode on.
        check("it went the normal way (single-instance check or a full run)",
              "already running" in text
              or (text.count("Start.") == 1 and "Ended." in text), text)

        print("two test copies on one data folder")
        first = subprocess.Popen([str(exe), "--crash", "none", *test, "8"],
                                 env=env, creationflags=DEFAULT_ERROR_MODE)
        try:
            time.sleep(3)
            code = run(exe, env, "--crash", "none", *test, "3")
            check("the second one is refused (exit 3)", code == 3, code)
            first.wait(timeout=40)
        finally:
            if first.poll() is None:
                first.kill()
                first.wait(timeout=10)
        check("and leaves the first one's log alone",
              written().count("Test run (--crash none)") == 1,
              written().count("Test run (--crash none)"))

        print("the user signs out of Windows")
        leaving = subprocess.Popen([str(exe), "--crash", "none", *test, "8"],
                                   env=env, creationflags=DEFAULT_ERROR_MODE)
        try:
            answer = end_the_session(leaving.pid)
            code = leaving.wait(timeout=40)
        finally:
            if leaving.poll() is None:
                leaving.kill()
                leaving.wait(timeout=10)
        this_run = written().rsplit("Start.", 1)[-1]
        check("the app lets Windows go on", answer == 1, answer)
        check("and its log says how the run ended, once",
              code == 0 and this_run.count("Ended") == 1
              and "Ended: the user is signing out" in this_run,
              (code, this_run))

        print("native: the process dies below Python")
        code = run(exe, env, "--crash", "native", *test, "5")
        check("it really dies of an access violation", code == 0xC0000005,
              hex(code) if code is not None else code)
        recorded = windows_records_crashes(exe)
        if recorded is None:
            not_checked("Windows records the crash of this copy",
                        "Windows on this computer records no crash at all")
        else:
            check("Windows records the crash of this copy", recorded)
        trace = data / "crash-trace.txt"
        check("faulthandler wrote its trace", trace.exists() and trace
              .read_text(encoding="utf-8", errors="replace").strip() != "")

        print("tk: an error in a window callback")
        code = run(exe, env, "--crash", "tk", *test, "4")
        text = written()
        check("the app carries on and ends normally", code == 0
              and text.rstrip().endswith("Ended."), code)
        check("its start reported the native crash's trace",
              "The previous run crashed below Python" in text
              and "Windows fatal exception" in text, text[-600:])
        if recorded is None:
            not_checked("and the record Windows keeps of it", "there is none")
        else:
            check("and the record Windows keeps of it",
                  "Windows recorded a crash of this program" in text
                  and "c0000005" in text, text[-600:])
        check("the callback error is in the log",
              "Unhandled error (window): ZeroDivisionError" in text,
              text[-600:])

        print("thread: an error that ends a thread")
        code = run(exe, env, "--crash", "thread", *test, "4")
        check("the app carries on and ends normally", code == 0, code)
        check("the thread's error is in the log",
              "Unhandled error (thread crash-test): RuntimeError" in written(),
              written()[-400:])

        print("main: an error that ends the app")
        code = run(exe, env, "--crash", "main", *test, "4")
        check("the app ends with 1, without a message box", code == 1, code)
        check("the error is in the log",
              "Unhandled error (main): RuntimeError: crash on purpose"
              in written(), written()[-400:])

        print("and a clean start after all that")
        code = run(exe, env, "--crash", "none", *test, "3")
        text = written()
        check("ends normally", code == 0 and text.rstrip().endswith("Ended."),
              code)
        for what, needle in (
                ("the native trace", "The previous run crashed below Python"),
                ("the Windows record", "Windows recorded a crash"),
                ("the callback error", "Unhandled error (window)"),
                ("the thread error", "Unhandled error (thread"),
                ("the main error", "Unhandled error (main)")):
            if recorded is None and what == "the Windows record":
                not_checked(f"{what} is in the log exactly once",
                            "there is none")
                continue
            check(f"{what} is in the log exactly once",
                  text.count(needle) == 1, text.count(needle))
        check("no path from the user's profile in the log",
              "\\Users\\" not in text and str(work) not in text,
              [l for l in text.splitlines() if "Users" in l][:3])

        real_after = real_marks()
        check("the real log of the installed app was not written into",
              real_after == real_before, real_after - real_before)
    finally:
        # ignore_errors: Windows holds the libraries of a process that has
        # only just ended, and nothing depends on the folder being gone.
        shutil.rmtree(work, ignore_errors=True)

    print()
    if NOT_CHECKED:
        print(f"{len(NOT_CHECKED)} NOT CHECKED: {', '.join(NOT_CHECKED)}")
    if FAILED:
        print(f"{len(FAILED)} check(s) FAILED: {', '.join(FAILED)}")
        return 1
    print("all other checks passed" if NOT_CHECKED else "all checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
