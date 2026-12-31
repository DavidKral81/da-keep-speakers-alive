"""
Da Keep Speakers Alive - keeps powered speakers from falling asleep.

How it works:
  Powered speakers and AV amplifiers switch to standby after a few minutes
  without an input signal, and then swallow the first fraction of a second of
  everything that comes afterwards. The app therefore sends a short sine burst
  every 'interval_s' seconds: low enough and quiet enough that nobody hears it,
  loud enough that the speaker's signal detector notices it.

Why a short PULSE and not a permanent tone (what SoundKeeper and SpeakerAwake
do): this machine sleeps in Modern Standby (S0), where a permanently open
audio stream can keep the system out of its low power state. A 0.4 s burst
every three minutes, with a second of silence on either side of it so that it
does not click, leaves the output alone for the rest of the time.

Why a running process and not a scheduled task every three minutes: 480 starts
of the interpreter a day, and Task Scheduler is exactly the place where
"wake the computer to run this task" gets switched on by accident. A running
process has nothing to wake anything with - in hibernation it does not exist,
in S0 Windows freezes it.

It cannot be a Windows service: a service runs in session 0, where audio does
not physically play. A locked screen or a switched-off monitor does not end
the session, so "works while the screen is locked" is satisfied anyway.
"""

import ctypes
import faulthandler
import hashlib
import importlib.util
import json
import math
import os
import re
import subprocess
import sys
import threading
import time
import tkinter as tk
import traceback
from ctypes import wintypes
from datetime import datetime, timedelta, timezone
from pathlib import Path
from xml.etree import ElementTree as ET
from xml.sax.saxutils import escape as xml_escape

import startup

APP_NAME = "Da Keep Speakers Alive"

HERE = Path(__file__).resolve().parent

# Where the data belongs (settings, log):
#   - run from source    -> next to the script, so everything stays together
#   - installed copy     -> into the user profile, because the program folder
#     is not a place to write into
#   - the tests          -> wherever DKSA_DATA_DIR says. Read from the sources
#     only, and it has to be set before the import: load_cfg() runs during it
#     and may already write a file.
if getattr(sys, "frozen", False):
    DATA = Path(os.environ.get("APPDATA", HERE)) / APP_NAME
    DATA.mkdir(parents=True, exist_ok=True)
    PROGRAM = Path(sys.executable).resolve().parent
else:
    DATA = Path(os.environ.get("DKSA_DATA_DIR") or HERE)
    PROGRAM = HERE

# Started by Task Scheduler, which does it every few minutes in case the app
# has died. Settled here, above the imports below: they take most of the time
# a start needs, and nearly every one of these starts ends on this line.
SCHEDULED = "--scheduled" in sys.argv
if __name__ == "__main__" and SCHEDULED and startup.nothing_to_do(DATA):
    sys.exit(0)

# numpy reserves working memory for every thread the processor can run the
# moment it is loaded, some 21 MB for each - for an app that computes one short
# sine wave. It has to be told before the import. Measured: 30 MB reserved in
# all with this line.
os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")

import numpy as np                                      # noqa: E402
from PIL import Image, ImageDraw                        # noqa: E402
import pystray                                          # noqa: E402

import marks                                            # noqa: E402
import texts                                            # noqa: E402
from texts import t as tx                               # noqa: E402
from texts import en as tx_en      # noqa: E402 - for the log, always English
from version import VERSION, PROJECT_URL                # noqa: E402


def _load_sounddevice():
    """(the sounddevice module, why the audio library did not start or None).

    Importing the module starts the library as its very last step, and when
    that failed - Windows still busy signing the user in, say - the import
    failed with it and the app was gone before it could show or log a thing.
    The module is complete by then, so it is kept: refresh_devices() starts
    the library as soon as Windows lets it.
    """
    try:
        import sounddevice
        return sounddevice, None
    except ImportError:
        raise                       # really missing: nothing to wait for
    except Exception as error:      # PortAudioError, from its last line
        first = error
    spec = importlib.util.find_spec("sounddevice")
    module = importlib.util.module_from_spec(spec)
    sys.modules["sounddevice"] = module
    try:
        spec.loader.exec_module(module)
    except Exception:
        if not hasattr(module, "_exit_handler"):
            del sys.modules["sounddevice"]
            raise                   # it broke earlier than at the last step
    return module, first


sd, SOUND_START_ERROR = _load_sounddevice()

# A console on a Czech Windows is cp1250, and "Sluchátka (ØMNI USB+)" does
# not fit in it: print() then raises UnicodeEncodeError instead of printing.
# That takes down whatever was running - and it does it on the path that
# matters most, because a device name reaches the output mostly when something
# is being reported about that device. Unprintable characters become "?"
# instead; the log file is UTF-8 and keeps the real name either way.
#
# Anything importing this module inherits the setting, which is deliberate:
# the tests print device names too, and a test that dies of an encoding error
# looks like a crash rather than the failed check it really is.
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(errors="replace")
    except (AttributeError, OSError, ValueError):
        # Not a real stream to configure. A --windowed build has none at all
        # (sys.stdout is None), and a redirected pipe may refuse - neither is
        # worth stopping for, since the only thing lost is nicer console text.
        pass

CFG_PATH = DATA / "config.json"
LOG_PATH = DATA / "keep_alive.log"

# Window icon. In the packaged build it sits next to the program, otherwise
# next to the sources.
_icon_file = ((Path(sys._MEIPASS) if getattr(sys, "frozen", False)
               else HERE / "icons") / "keep_alive.ico")
ICON_PATH = _icon_file if _icon_file.exists() else None

user32 = ctypes.windll.user32


# ---------------------------------------------------------------- settings

# The single source of truth for default settings. The shipped
# config.default.json is only a commented copy of these values - test_logic.py
# checks that the two never drift apart.
#
# The signal defaults come from a measurement on real speakers:
# 20 Hz at 1 % of full scale came out inaudible in a quiet room and still
# counts as signal for them.
DEFAULTS = {
    "active": True,
    "use_default_device": True,   # follow whatever Windows plays through
    "devices": [],                # extra outputs, remembered by NAME
    "interval_s": 180,
    # Keep pulsing for a minute after the app starts, the machine wakes up or a
    # speaker is plugged in - see Engine.FOLLOW_UPS for what that is for. ON by
    # default, unlike amp_correction: this one does not change what leaves the
    # machine, only how often an inaudible pulse is repeated in the one moment
    # it is known to go missing.
    "repeat_after_wake": True,
    "freq_hz": 20,
    "amp_percent": 1.0,
    # Raise the pulse by whatever the Windows volume slider takes off it, so
    # the speaker hears amp_percent whatever the slider says. Off by default:
    # it changes what leaves the machine, and a setting that does that should
    # be the user's own doing rather than something an update switched on.
    "amp_correction": False,
    "duration_s": 0.4,
    # Not in the window on purpose: without a fade the burst starts and ends
    # with a step, and a step is broadband noise - a click you hear far better
    # than the tone itself. It is clamped to the pulse length in make_pulse().
    "fade_s": 0.05,
    "language": "cs",
    "log": True,
    "window_geometry": "",        # remembered window size and position
}


def read_json(path):
    """JSON out of a file, tolerating a byte order mark at the start.

    Notepad saves UTF-8 WITH a BOM, and so does PowerShell's
    `Set-Content -Encoding utf8`. json.loads() refuses those three bytes, so
    without "utf-8-sig" every setting the user edited by hand would fall back
    to the defaults - which is exactly what happened here.
    Writing stays plain "utf-8", so we never produce a BOM ourselves.
    """
    return json.loads(path.read_text(encoding="utf-8-sig"))


PROBLEMS = []
_PROBLEMS_LOCK = threading.Lock()


def forget_problem(key):
    """Drop a problem that has just been put right.

    Only for a problem that describes a ONE-OFF action - a link that would not
    open, say. A single failed click must not leave a warning in the window for
    the rest of the session, when clicking again works.

    Never for a lasting condition (settings that cannot be read, a log that
    cannot be written): those stay until the app is restarted, because the
    condition does too.
    """
    with _PROBLEMS_LOCK:
        PROBLEMS[:] = [(k, a) for k, a in PROBLEMS if k != key]


def problem(key, **args):
    """Remember something that went wrong on the way, so it can be SEEN.

    print() is no use in the shipped build: PyInstaller's --windowed gives the
    process no console, so sys.stdout is None and print() does nothing at all.
    Anything reported that way was invisible to every user who did not run the
    app from the sources.

    Held as a key plus arguments, never as a finished sentence: the log wants
    English and the window wants the user's language, and a string that is
    already glued together cannot be taken apart again. Each problem is kept
    once - a log that cannot be written would otherwise say so on every line.
    """
    # Under a lock: the crash hooks add from any thread, and forget_problem()
    # rewrites the whole list - unlocked, an addition in between was lost.
    with _PROBLEMS_LOCK:
        if (key, args) not in PROBLEMS:
            PROBLEMS.append((key, args))


def load_cfg():
    """Settings = defaults, overlaid with whatever the user has saved.

    Missing or damaged files must never stop the app: a fresh clone has no
    config.json at all, and a half-written file should not be fatal either.
    """
    cfg = dict(DEFAULTS)
    if not CFG_PATH.exists():
        # first run of an installed copy: start from the shipped template
        template = PROGRAM / "config.default.json"
        if template.exists():
            cfg_text = template.read_text(encoding="utf-8-sig")
            CFG_PATH.write_text(cfg_text, encoding="utf-8")
    if CFG_PATH.exists():
        try:
            saved = read_json(CFG_PATH)
            # keys starting with "_" are comments in config.default.json
            cfg.update({k: v for k, v in saved.items()
                        if not k.startswith("_")})
        except (OSError, ValueError) as error:
            # Damaged settings must be visible, not silently ignored - and
            # this is the worst one to lose quietly: the chosen speakers live
            # in that file, so the app would go on pulsing at the wrong output
            # while the user thinks nothing has changed.
            problem("warn_config", error=str(error))
    return cfg


def save_cfg(cfg):
    CFG_PATH.write_text(json.dumps(cfg, indent=2, ensure_ascii=False),
                        encoding="utf-8")


CFG = load_cfg()
texts.set_language(CFG.get("language", "cs"))

# Command line switches:
#   --show          open the settings window right at start
#   --pulse         send one pulse to the configured devices and quit
#   --quit-after N  quit on its own after N seconds (for the tests)
#   --no-dialog     never show a message box (for the tests)
#   --scheduled     started by Task Scheduler, see the top of this file
SHOW_AT_START = "--show" in sys.argv
PULSE_ONLY = "--pulse" in sys.argv
NO_DIALOG = "--no-dialog" in sys.argv
QUIT_AFTER = 0.0
if "--quit-after" in sys.argv:
    QUIT_AFTER = float(sys.argv[sys.argv.index("--quit-after") + 1])

# --crash main|tk|thread|native|none: crash on purpose, for tests\test_crash.py.
# Only together with --no-dialog and --quit-after, so a stray switch can never
# make a normal start crash or hang on a message box. In this mode the check
# for a running instance is skipped: the test runs a copy next to the app the
# user has running (a second tray icon for a few seconds).
CRASHES = ("main", "tk", "thread", "native", "none")
CRASH = ""
if ("--crash" in sys.argv and NO_DIALOG
        and math.isfinite(QUIT_AFTER) and QUIT_AFTER > 0
        and sys.argv.index("--crash") + 1 < len(sys.argv)
        and sys.argv[sys.argv.index("--crash") + 1] in CRASHES):
    CRASH = sys.argv[sys.argv.index("--crash") + 1]


LOG_MAX = 2_000_000      # 2 MB, then a new file is started


# One writer at a time: the engine, the tray, the window and the crash hooks
# all write, and a rotation in one thread must not split another's line - nor
# a crash block (log_crash holds it for the whole block).
_LOG_LOCK = threading.RLock()


# 5-21: a local or domain account, 12-1: a work or school one.
_SID_TEXT = re.compile(r"(S-1-(?:5-21|12-1))(?:-\d+)+")


def _private(text):
    """Mask what identifies the user in a text bound for the log.

    An error's own text often carries a full path (a file that would not
    open), and a failed system query its command line with the user's SID.
    The manuals tell the user to report crash lines on the project page.

    Any run of slashes separates the parts: Python quotes the file name of an
    OSError with every backslash doubled, and other code writes "/".
    """
    # Not Path.home(): that raises where Windows names no profile folder, and
    # writing a line must never fail over what the line says.
    home = os.path.expanduser("~")
    if len(home) > 3:                  # never mask a bare "C:\"
        parts = [re.escape(part) for part in re.split(r"[\\/]+", home) if part]
        text = re.sub(r"[\\/]+".join(parts) + r"(?!\w)", "%USERPROFILE%",
                      text, flags=re.IGNORECASE)
    return _SID_TEXT.sub(r"\1-...", text)


def log(msg):
    """Write one line. True when it really reached the file - the crash trace
    is emptied only once its copy in the log is known to be there."""
    with _LOG_LOCK:
        return _write_log(msg)


def _write_log(msg):
    # Masked here, on the one way into the log, so no line can forget to.
    line = f"{datetime.now():%d.%m.%Y %H:%M:%S}  {_private(msg)}"
    print(line)
    if not CFG.get("log", True):
        return False
    try:
        # Rotation: once the size is exceeded the file moves aside as .1
        # (overwriting the previous .1) - so at most two files are kept.
        if LOG_PATH.exists() and LOG_PATH.stat().st_size > LOG_MAX:
            previous = LOG_PATH.with_suffix(".log.1")
            previous.unlink(missing_ok=True)
            LOG_PATH.rename(previous)
    except OSError as error:
        # Not swallowed: the rename fails when something else holds the file,
        # and the only sign would be a log quietly growing past its limit
        # forever. Writing carries on below - an oversized log still beats
        # no log.
        problem("warn_log_rotate", error=str(error))
    try:
        with LOG_PATH.open("a", encoding="utf-8") as f:
            f.write(line + "\n")
        return True
    except OSError as error:
        # Cannot go into the log - the log is the thing that just failed. The
        # window shows it instead.
        problem("warn_log", error=str(error))
        return False


def log_pending_problems():
    """Write out what went wrong before there WAS a log (load_cfg runs first).

    Called from main(), not at import time. The tests import this module and
    only then redirect LOG_PATH, so writing here on import would put a line
    into the user's real log the moment their config.json happened to be
    damaged - the very thing the redirection exists to prevent.

    In English, like every other line in the log, whatever language the window
    is speaking. list() because a failing write appends to PROBLEMS while we
    are walking it.
    """
    for key, args in list(PROBLEMS):
        log(texts.en(key, **args))


# ------------------------------------------------------- unhandled errors

# What has been written this run, so an error repeating itself - a window
# callback fires 25 times a second while the pulse bar runs - cannot push the
# real history out through the 2 MB rotation.
_crashes_said = set()
CRASH_FRAMES = 12        # the innermost frames are the ones that tell
CRASH_ENTRIES = 20       # different errors written per run, at most


def log_crash(where, kind, value, tb):
    """Write an error nothing else caught into the log, with where it happened.

    The packaged build has no console. Before this, an error that ended the
    app, a thread or a window callback went nowhere: the log just showed a
    "Start." with no "Ended." before it, and nothing said why.

    Files are named by their last two parts only. The full path lives in the
    user's profile (their name, a synced drive), and none of that helps to
    find the line.
    """
    frames = traceback.extract_tb(tb)[-CRASH_FRAMES:] if tb else []
    first = f"Unhandled error ({where}): {kind.__name__}: {value}"
    last = (f"{frames[-1].filename}:{frames[-1].lineno}" if frames else "")
    signature = (first, last)
    # The whole block under the log's own lock: two threads failing at once
    # must not interleave their frames, nor a rotation split a block.
    with _LOG_LOCK:
        if signature in _crashes_said:
            return
        if len(_crashes_said) >= CRASH_ENTRIES:
            # An error whose text changes every time (a counter, a time in
            # it) looks new on every call; past the cap it is said once.
            if len(_crashes_said) == CRASH_ENTRIES:
                _crashes_said.add(("cap", ""))
                log(f"Unhandled errors are not written any more this run "
                    f"(the first {CRASH_ENTRIES} are above).")
            return
        _crashes_said.add(signature)
        log(first)
        for frame in frames:
            short = "/".join(Path(frame.filename).parts[-2:])
            log(f"  at {short}:{frame.lineno} in {frame.name}")


def _main_crashed(kind, value, tb):
    try:
        log_crash("main", kind, value, tb)
    finally:
        if NO_DIALOG:
            # The packaged build shows its own "Unhandled exception" box
            # after this hook returns, and waits for someone to close it. A
            # test run must not wait for anyone - not even when writing the
            # log failed in here.
            os._exit(1)


def _thread_crashed(args):
    if issubclass(args.exc_type, SystemExit):
        return              # a thread that simply ends is not an error
    name = args.thread.name if args.thread else "?"
    log_crash(f"thread {name}", args.exc_type, args.exc_value,
              args.exc_traceback)


def install_crash_hooks(root=None):
    """Route errors nothing caught into the log.

    Only for the running app, never on import: the tests import this module
    and only then redirect the log, so hooks taken over at import would write
    a test's own crash into the user's real log.

    Measured on a --windowed PyInstaller build: it calls
    sys.excepthook first and only then shows its own message box, so the hook
    is enough and the box stays as the thing the user sees.
    """
    sys.excepthook = _main_crashed
    threading.excepthook = _thread_crashed
    if root is not None:
        def callback_crashed(kind, value, tb):
            # Tk prints these to sys.stderr - None in the packaged build -
            # and carries on, so the window would just stop doing something.
            log_crash("window", kind, value, tb)
            problem("warn_tk", error=f"{kind.__name__}: {value}")
        root.report_callback_exception = callback_crashed


if __name__ == "__main__":
    # As early as the log allows, so the rest of the start-up (the engine,
    # the audio library) is covered too. The window joins in main().
    install_crash_hooks()


# A crash below Python - an access violation in a driver or the audio library
# - ends the process before any hook above can run. faulthandler writes the
# stack into this file at that moment; the next start copies it into the log.
CRASH_TRACE = DATA / "crash-trace.txt"
CRASH_TRACE_LINES = 40
CRASH_TRACE_BYTES = 64_000
CRASH_LINE_CHARS = 300
_trace_file = None


def _short_paths(line):
    """`File "C:\\Users\\...\\windows\\keep_alive.py"` -> `windows/keep_alive.py`,
    for the same reason log_crash() shortens them."""
    return re.sub(r'File "([^"]+)"',
                  lambda m: 'File "' + "/".join(Path(m[1]).parts[-2:]) + '"',
                  line)


def start_crash_trace():
    """Report what the previous run left behind, then arm the trace for this one.

    Only for the instance that really runs (after the single-instance check):
    a second copy opening the file would wipe the trace of the one running.

    Measured before relying on it: 30 pulses with the volume
    correction on (COM reads, PortAudio) under faulthandler wrote nothing - a
    handled Windows exception would have shown up as a false crash.
    """
    global _trace_file
    try:
        # Read by size, not whole: a damaged or enormous file must not hold
        # up the start (faulthandler writes a few kB at most).
        if CRASH_TRACE.is_file():
            with CRASH_TRACE.open("rb") as f:
                earlier = (f.read(CRASH_TRACE_BYTES)
                           .decode("utf-8", errors="replace").strip())
        else:
            earlier = ""
    except OSError as error:
        _trace_trouble(error)
        earlier = ""
    if earlier:
        lines = earlier.splitlines()
        written = [log("The previous run crashed below Python; "
                       "what it left behind:")]
        for line in lines[:CRASH_TRACE_LINES]:
            if line.strip():
                written.append(log("  " + _private(_short_paths(
                    line.rstrip()))[:CRASH_LINE_CHARS]))
        if len(lines) > CRASH_TRACE_LINES:
            written.append(log(f"  ...and {len(lines) - CRASH_TRACE_LINES} "
                               "more lines"))
        if not all(written):
            # The log did not take it (locked, read-only, switched off): this
            # file is the only record of that crash, so it is set aside
            # before the new run empties it.
            try:
                CRASH_TRACE.with_name("crash-trace.1.txt").write_text(
                    earlier, encoding="utf-8")
            except OSError as error:
                _trace_trouble(error)
    try:
        # "w" empties it: what was in it is in the log now, or set aside.
        _trace_file = CRASH_TRACE.open("w", encoding="utf-8")
        faulthandler.enable(_trace_file)
    except (OSError, RuntimeError, ValueError) as error:
        _trace_trouble(error)
        _trace_file = None


def _trace_trouble(error):
    # Runs after log_pending_problems(), so it goes to the log here as well.
    problem("warn_trace", error=str(error))
    log(texts.en("warn_trace", error=str(error)))


_ended = False


def say_ended(line="Ended."):
    """Close the run in the log - once, whichever way it ends.

    Two threads can get here: the main one after the user quits, and the one
    listening for the end of the Windows session. Signing out makes both of
    them arrive, and one run must not end twice in the log.
    """
    global _ended
    with _LOG_LOCK:
        if _ended:
            return
        _ended = True
        stop_crash_trace()
        log(line)


def run_goes_on():
    """The end of the Windows session was announced, and did not come.

    The run has its last line in the log and its crash trace is disarmed. Left
    like that, the app would sit next to the clock looking well and never send
    a pulse or a word again.
    """
    global _ended
    with _LOG_LOCK:
        if not _ended:
            return
        _ended = False
        log("Windows did not end the session after all - carrying on.")
        start_crash_trace()


def stop_crash_trace():
    """A clean end: disarm and leave the file empty for the next start."""
    global _trace_file
    if _trace_file is None:
        return
    faulthandler.disable()
    try:
        _trace_file.seek(0)
        _trace_file.truncate()
    except OSError as error:
        # The next start would report this run as a crash - say why here.
        log(f"Could not empty {CRASH_TRACE.name}: {error}")
    finally:
        _trace_file.close()
        _trace_file = None


# Windows writes its own record of every crash ("Application Error", 1000),
# also of the ones faulthandler never got to write down. Read at the next
# start and copied into the log, once.
CRASH_RECORD_DAYS = 14
CRASH_RECORDS_SHOWN = 10
_SAFE_NAME = re.compile(r"^[A-Za-z0-9._-]+$")
_SAFE_SID = re.compile(r"^S-1-[0-9-]+$")
_EVENT_NS = "{http://schemas.microsoft.com/win/2004/08/events/event}"


def _run_quietly(args):
    """(exit code, stdout, stderr) of a command, without a console flashing up.
    A list, never a shell line: nothing in it is ever parsed as a command."""
    done = subprocess.run(args, capture_output=True, timeout=20,
                          creationflags=0x08000000)    # CREATE_NO_WINDOW
    return done.returncode, done.stdout, done.stderr


def _logged_so_far():
    """Both log files as one text, read once per start (up to 4 MB)."""
    text = ""
    for path in (LOG_PATH.with_suffix(".log.1"), LOG_PATH):
        try:
            if path.exists():
                text += path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            # Unreadable means "not known to be there": a record written twice
            # is a smaller harm than one never written.
            pass
    return text


def _system_tool(name):
    """Full path in the Windows system folder. A bare name would be looked up
    in the program's own folder and the current one first."""
    buffer = ctypes.create_unicode_buffer(260)
    ctypes.windll.kernel32.GetSystemDirectoryW(buffer, 260)
    return str(Path(buffer.value or r"C:\Windows\System32") / name)


def report_windows_crashes(exe=None, run=None):
    """Copy the crash records Windows keeps of THIS program into the log.

    Only records of this very file (another copy has a log of its own), of
    this user and of the last CRASH_RECORD_DAYS days. Each one ends with
    `[report <id>]` - or `[run <pid>-<start>]` when Windows gave it no id -
    and a record whose mark is already in the log or in the rotated .log.1
    is not written again. Nothing is stored for that.

    Only the module's name goes into the log, not its path: that lives in
    the user's profile more often than not.

    The record format was measured on this machine on a crash
    of a test build: named fields in EventData, the user's SID in System.
    "Application Hang" (1002) is not read: no sample of it to measure.
    """
    exe = Path(exe or sys.executable)
    run = run or _run_quietly
    name = exe.name
    if not _SAFE_NAME.match(name):
        # The name goes into the query text; anything outside this set could
        # change what the query means.
        log(f"Crash records of Windows not read: the program name {name!r} "
            "does not fit the query.")
        return
    try:
        code, out, err = run([_system_tool("whoami.exe"), "/user", "/fo",
                              "csv", "/nh"])
        sid = out.decode("ascii", "replace").strip().split(",")[-1].strip('"')
        if code != 0 or not _SAFE_SID.match(sid):
            # Not its output: that starts with the user's account name.
            raise OSError(f"whoami answered {code} without a usable SID")
        query = ("*[System[Provider[@Name='Application Error'] and "
                 f"(EventID=1000) and Security[@UserID='{sid}'] and "
                 "TimeCreated[timediff(@SystemTime) <= "
                 f"{CRASH_RECORD_DAYS * 86_400_000}]] and "
                 f"EventData[Data[@Name='AppName']='{name}']]")
        code, out, err = run([_system_tool("wevtutil.exe"), "qe",
                              "Application", "/q:" + query, "/f:xml",
                              "/rd:true", "/c:200", "/uni:true"])
        if code != 0:
            # With /uni:true the error text is UTF-16 too, but without the
            # byte order mark the output has (measured).
            raise OSError(f"wevtutil answered {code}: "
                          f"{err.decode('utf-16-le', 'replace')[:120].strip()}")
        text = out.decode("utf-16") if out else ""
        events = ET.fromstring(f"<Events>{text}</Events>")
    except Exception as error:
        # Everything, on purpose: this runs at start-up, and a check that
        # cannot be done must never stop the app. It is said, not swallowed.
        # _private(): a failed or timed-out command carries its command line,
        # and with it the user's SID.
        log(_private(f"Could not read the crash records of Windows: "
                     f"{type(error).__name__}: {error}"))
        return

    logged = _logged_so_far()
    taken = set()            # the same record twice in one answer
    new = []
    for event in events:
        data = {d.get("Name"): (d.text or "")
                for d in event.iter(_EVENT_NS + "Data")}
        if os.path.normcase(os.path.normpath(data.get("AppPath", ""))) != \
                os.path.normcase(os.path.normpath(str(exe))):
            continue
        report = data.get("IntegratorReportId", "").strip()
        marker = (f"[report {report}]" if report else
                  f"[run {data.get('ProcessId', '?')}-"
                  f"{data.get('ProcessCreationTime', '?')}]")
        if marker in logged or marker in taken:
            continue
        taken.add(marker)
        created = event.find(f"{_EVENT_NS}System/{_EVENT_NS}TimeCreated")
        stamp = created.get("SystemTime", "") if created is not None else ""
        try:
            when = (datetime.strptime(stamp[:19], "%Y-%m-%dT%H:%M:%S")
                    .replace(tzinfo=timezone.utc).astimezone()
                    .strftime("%d.%m.%Y %H:%M:%S"))
        except ValueError:
            when = stamp or "?"
        module = Path(data.get("ModuleName", "") or "?").name
        new.append(f"Windows recorded a crash of this program at {when}: "
                   f"code {data.get('ExceptionCode', '?')} in {module} "
                   f"{marker}")
    # The query reads newest first: the newest ten are the ones shown, and
    # they go in oldest first, like the rest of the log.
    for line in reversed(new[:CRASH_RECORDS_SHOWN]):
        log(line)
    if len(new) > CRASH_RECORDS_SHOWN:
        log(f"  ...and {len(new) - CRASH_RECORDS_SHOWN} more")


# ---------------------------------------------------------------- audio

# PortAudio offers the same speakers through several host APIs. WASAPI is the
# native one on Windows; MME and DirectSound add latency and resampling.
HOSTAPI = "Windows WASAPI"

# PortAudio reads the list of devices once, when it starts up. A device
# plugged in afterwards - or a change of the Windows default output - is
# invisible until it is restarted, hence refresh(). The lock keeps that from
# happening while a pulse is playing.
AUDIO_LOCK = threading.RLock()


_library_trouble = None             # so one fault is not logged every scan


def refresh_devices():
    """Re-read the device list from Windows. Returns True when it worked, and
    False when the audio library is down - the next call then starts it."""
    global _library_trouble
    with AUDIO_LOCK:
        try:
            # Only what runs can be stopped. A restart that got stuck half way
            # leaves the library down, and stopping it once more is an error:
            # that used to end every later attempt before it reached the start
            # below, so the app stayed silent until it was restarted.
            if sd._initialized:
                sd._terminate()
            sd._initialize()
        except Exception as error:
            if str(error) != _library_trouble:
                _library_trouble = str(error)
                log(f"Could not re-read the device list: {error}")
            return False
        if _library_trouble is not None:
            _library_trouble = None
            log("The audio library is running again.")
        return True


def _hostapi_index():
    for index, api in enumerate(sd.query_hostapis()):
        if api["name"] == HOSTAPI:
            return index
    return None


# The list as it was last read, by whoever read it, and which output was the
# default - see outputs_for_window(). Replaced whole, never changed in place.
_last_outputs = ([], None)
_outputs_trouble = None


def read_outputs():
    """outputs(), remembered for a window that opens during a pulse."""
    global _last_outputs
    with AUDIO_LOCK:
        _last_outputs = (outputs(), default_output())
        return _last_outputs[0]


def outputs_for_window():
    """(outputs, index of the default one) without ever holding up the window.

    The engine keeps the lock for the whole of a pulse, and opening an output
    has been seen to take minutes on a machine that was struggling. The window
    waiting for that lock is a window that does not respond. So it waits a
    moment only, and then goes by the list as it was last read.

    Nor can a library that is down take the window with it. The engine keeps
    starting it and shows what is wrong; here the last list has to do.
    """
    global _outputs_trouble
    if AUDIO_LOCK.acquire(timeout=0.2):
        try:
            read_outputs()
            _outputs_trouble = None
        except Exception as error:      # whatever the sound system throws
            if str(error) != _outputs_trouble:
                _outputs_trouble = str(error)
                log(f"The list of outputs could not be read: {error}")
        finally:
            AUDIO_LOCK.release()
    return _last_outputs


def outputs():
    """Every usable WASAPI output as a dict - what the window lists.

    Under the lock as well: the window asks for the list from the Tk thread
    while the engine may be in the middle of restarting PortAudio, and asking
    a half-restarted PortAudio is how a process dies without a message.
    """
    with AUDIO_LOCK:
        api = _hostapi_index()
        found = []
        for index, device in enumerate(sd.query_devices()):
            if device["max_output_channels"] < 1:
                continue
            if api is not None and device["hostapi"] != api:
                continue
            found.append({
                "index": index,
                "name": device["name"],
                "samplerate": int(device["default_samplerate"]),
                "channels": min(2, int(device["max_output_channels"])),
            })
        return found


def default_output():
    """Index of the output Windows currently plays through, or None.

    sd.default.device would answer for PortAudio's default host API, which is
    MME on Windows - a different numbering than the one the app works with.
    The default has to be taken from the WASAPI host API itself.

    Under the lock for the same reason as outputs(): the window asks from the
    Tk thread while the engine may be between _terminate() and _initialize(),
    and asking a half-restarted PortAudio is how a process dies without a
    message.
    """
    with AUDIO_LOCK:
        api = _hostapi_index()
        if api is None:
            return None
        index = sd.query_hostapis(api)["default_output_device"]
        return None if index is None or index < 0 else int(index)


def _plain(name):
    """A device name with NOTHING dropped - only case and edges evened out.

    The narrow counterpart to _key(): it still tells two ports of one model
    apart, which is what makes it the right thing to try first when the
    question is about one particular endpoint rather than about a saved
    choice. Both go through here, so the two can never disagree about case
    or stray spaces.
    """
    return name.casefold().strip()


def _key(name):
    """A device name reduced to what stays the same between reconnections.

    Windows numbers outputs in the name itself - "Speakers (4 - USB Advanced
    Audio Device)" becomes "(5 - ..." after being plugged into another port.
    The number sits either inside the brackets or right at the front
    ("3 - MON27X (AMD High Definition Audio Device)"); both are dropped, so
    the saved choice still matches.

    What it buys costs something: two outputs of one model plugged in at once
    reduce to ONE key. That is the right trade for finding a saved device
    again, and the wrong one for reading a figure off a particular endpoint -
    see gain_for(), which asks with the full name first.
    """
    without_number = re.sub(r"\(\s*\d+\s*-\s*", "(", name)
    without_number = re.sub(r"^\s*\d+\s*-\s*", "", without_number)
    return _plain(without_number)


def find_output(name, devices=None):
    """The device saved under this name, or None when it is not connected."""
    devices = outputs() if devices is None else devices
    for device in devices:              # exact name first
        if device["name"] == name:
            return device
    wanted = _key(name)
    for device in devices:              # then ignoring the port number
        if _key(device["name"]) == wanted:
            return device
    return None


def targets(devices=None):
    """(list of devices to play to, list of names that are missing)."""
    devices = outputs() if devices is None else devices
    chosen, missing, seen = [], [], set()
    if CFG.get("use_default_device", True):
        index = default_output()
        for device in devices:
            if device["index"] == index:
                chosen.append(device)
                seen.add(_key(device["name"]))
    for name in CFG.get("devices", []):
        device = find_output(name, devices)
        if device is None:
            missing.append(name)
        elif _key(device["name"]) not in seen:
            chosen.append(device)
            seen.add(_key(device["name"]))
    return chosen, missing


# --------------------------------------- what Windows does to the sound first
#
# PortAudio knows nothing about the volume slider or the mute switch: a muted
# output stays in its list under the same name, with the same channels, and
# accepts the pulse without a murmur - while the speakers sleep through it
# exactly as if nothing had been sent. Un-muting is therefore the same moment
# as plugging in, and deserves the same pulse.
#
# The same slider matters while the pulse IS getting through. Windows attenuates
# it like any other sound, so a pulse asked to be 1 % of full scale leaves the
# machine at 1 % OF THE SLIDER - and at a low setting that is little enough for
# the speakers to sleep straight through it. That is what the amp_correction
# setting undoes; see corrected_amp().
#
# Both live in Windows Core Audio, so reading them means calling COM by hand.
# That is the hundred lines below, and it buys not having to put pycaw and
# comtypes into the installer for three numbers.
#
# Volume at zero counts as silenced as well: it stops the pulse just as
# completely, and someone sliding it back up expects what un-muting gives.
#
# Measured here, from inside the app rather than a prototype: one full look -
# every active output, its name, its mute flag, its level and its attenuation -
# takes 6.6 ms (median of 20, min 5.0, max 10.0; four outputs on this
# machine). It rides along with the device scan, measured at 52 ms, so it
# runs once every SCAN_S and needs no timer of its own.

_ole32 = ctypes.windll.ole32

_S_OK = 0
_S_FALSE = 1
_CLSCTX_ALL = 23
_COINIT_MULTITHREADED = 0
_E_RENDER = 0                       # EDataFlow: outputs, not microphones
_E_MULTIMEDIA = 1                   # ERole
_E_NOTFOUND = 0x80070490
_DEVICE_STATE_ACTIVE = 0x1
_STGM_READ = 0
_VT_LPWSTR = 31


class _GUID(ctypes.Structure):
    _fields_ = [("Data1", wintypes.DWORD), ("Data2", wintypes.WORD),
                ("Data3", wintypes.WORD), ("Data4", ctypes.c_byte * 8)]


class _PROPERTYKEY(ctypes.Structure):
    _fields_ = [("fmtid", _GUID), ("pid", wintypes.DWORD)]


class _PROPVARIANT(ctypes.Structure):
    # vt and three reserved WORDs fill the first eight bytes; the union with
    # the string pointer starts after them.
    _fields_ = [("vt", wintypes.WORD), ("r1", wintypes.WORD),
                ("r2", wintypes.WORD), ("r3", wintypes.WORD),
                ("pwsz", ctypes.c_void_p), ("_rest", ctypes.c_void_p)]


def _guid(text):
    value = _GUID()
    if _ole32.CLSIDFromString(ctypes.c_wchar_p(text), ctypes.byref(value)):
        raise OSError(f"not a GUID: {text}")
    return value


_CLSID_ENUMERATOR = _guid("{BCDE0395-E52F-467C-8E3D-C4579291692E}")
_IID_ENUMERATOR = _guid("{A95664D2-9614-4F35-A746-DE8DB63617E6}")
_IID_VOLUME = _guid("{5CDF2C82-841E-4546-9722-0CF74078229A}")
_PKEY_FRIENDLY_NAME = _PROPERTYKEY(
    _guid("{A45C254E-DF1C-4EFD-8020-67D146A850E0}"), 14)

_endpoint_problem = None                # the last failure, so the log gets it once
_quiet_endpoints = set()                # which ones already said so, same reason
_collided_endpoints = {}                # which lost their correction: plain -> shown


def _slot(iface, index, restype, argtypes):
    """The function at vtable entry `index` of a raw COM interface pointer."""
    vtable = ctypes.cast(
        iface, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
    return ctypes.WINFUNCTYPE(restype, ctypes.c_void_p, *argtypes)(vtable[index])


def _com(iface, index, argtypes, *args):
    """Call a COM method that answers with an HRESULT. Raises when it fails.

    The return type is a plain long, NOT ctypes.HRESULT. HRESULT carries its
    own check and raises before this code ever sees the value, which sounds
    convenient and costs the one thing worth having: measured here, a failing
    call came back as "OSError: [WinError -2147024809] The parameter is
    incorrect" with nothing to say WHICH of the five calls produced it. The
    vtable index below is the whole point of the message.

    Never silenced: a failed call means the mute state is unknown, and the one
    thing that must not happen is answering "not muted" to a question that was
    never really asked - see endpoint_state().
    """
    result = _slot(iface, index, ctypes.c_long, argtypes)(iface, *args)
    if result != _S_OK:
        raise OSError(f"Core Audio call {index}: 0x{result & 0xFFFFFFFF:08x}")


def _release(iface):
    _slot(iface, 2, ctypes.c_ulong, ())(iface)


def _friendly_name(device):
    """The endpoint name, the one Windows shows in the volume flyout."""
    store = ctypes.c_void_p()
    _com(device, 4, (wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p)),
         _STGM_READ, ctypes.byref(store))            # OpenPropertyStore
    try:
        value = _PROPVARIANT()
        _com(store, 5, (ctypes.POINTER(_PROPERTYKEY),
                        ctypes.POINTER(_PROPVARIANT)),
             ctypes.byref(_PKEY_FRIENDLY_NAME), ctypes.byref(value))  # GetValue
        try:
            if value.vt != _VT_LPWSTR or not value.pwsz:
                raise OSError("an endpoint without a name")
            return ctypes.wstring_at(value.pwsz)
        finally:
            _ole32.PropVariantClear(ctypes.byref(value))
    finally:
        _release(store)


def _endpoint_volume(device):
    """(silent, gain) for one output: is it stopped, and how much is left.

    `silent` is True when the output is muted or turned all the way down -
    either way the pulse plays into nothing.

    `gain` is the factor Windows multiplies the samples by before they reach
    the speaker, 0.0 to 1.0. It comes from GetMasterVolumeLevel, which answers
    in DECIBELS, and not from the scalar next to it: the scalar is the slider
    position, which Microsoft documents as "audio-tapered" - shaped to how
    loud it sounds, not to what it does to the signal. Half a slider is not
    half an amplitude. Decibels are defined as the attenuation itself, so
    10 ** (dB / 20) is the number the samples actually get multiplied by, and
    that is the one worth undoing.
    """
    volume = ctypes.c_void_p()
    _com(device, 3, (ctypes.POINTER(_GUID), wintypes.DWORD, ctypes.c_void_p,
                     ctypes.POINTER(ctypes.c_void_p)),
         ctypes.byref(_IID_VOLUME), _CLSCTX_ALL, None,
         ctypes.byref(volume))                       # Activate
    try:
        muted = wintypes.BOOL()
        _com(volume, 15, (ctypes.POINTER(wintypes.BOOL),),
             ctypes.byref(muted))                    # GetMute
        level = ctypes.c_float()
        _com(volume, 9, (ctypes.POINTER(ctypes.c_float),),
             ctypes.byref(level))                    # GetMasterVolumeLevelScalar
        decibels = ctypes.c_float()
        _com(volume, 8, (ctypes.POINTER(ctypes.c_float),),
             ctypes.byref(decibels))                 # GetMasterVolumeLevel
        silent = bool(muted.value) or level.value <= 0.0
        # Handed back as measured, not tidied up. Keeping a measurement honest
        # is worth more than making it convenient; the range it has to be in
        # for the arithmetic to make sense is enforced where the arithmetic
        # happens, in corrected_amp().
        return silent, 10.0 ** (decibels.value / 20.0)
    finally:
        _release(volume)


def _read_endpoints():
    """Ask Core Audio about every active output. Raises on any failure.

    The two mute sets are keyed by _key(), because they are matched against the
    list of devices to keep awake and have to survive a device being replugged
    into another port. The attenuations are keyed by the FULL name instead:
    they are a reading off one particular endpoint, and _key() would fold two
    ports of one model into a single entry where the last one walked wins.
    Which of the two to use is decided in gain_for(), not here.
    """
    enumerator = ctypes.c_void_p()
    result = _ole32.CoCreateInstance(
        ctypes.byref(_CLSID_ENUMERATOR), None, _CLSCTX_ALL,
        ctypes.byref(_IID_ENUMERATOR), ctypes.byref(enumerator))
    if result != _S_OK:
        raise OSError(f"no device enumerator: 0x{result & 0xFFFFFFFF:08x}")
    try:
        collection = ctypes.c_void_p()
        _com(enumerator, 3, (ctypes.c_int, wintypes.DWORD,
                             ctypes.POINTER(ctypes.c_void_p)),
             _E_RENDER, _DEVICE_STATE_ACTIVE,
             ctypes.byref(collection))               # EnumAudioEndpoints
        try:
            count = wintypes.UINT()
            _com(collection, 3, (ctypes.POINTER(wintypes.UINT),),
                 ctypes.byref(count))                # GetCount
            silent, unsure, gains = set(), set(), {}
            for position in range(count.value):
                device = ctypes.c_void_p()
                _com(collection, 4, (wintypes.UINT,
                                     ctypes.POINTER(ctypes.c_void_p)),
                     position, ctypes.byref(device))  # Item
                try:
                    # The name is read FIRST, even though only silent devices
                    # end up in a set. Without a name there is no way to say
                    # which device a failure belongs to - and a device that
                    # simply vanished from the answer looks exactly like one
                    # that was un-muted, which would pulse at it.
                    #
                    # A name that cannot be read is therefore NOT caught here:
                    # it throws, and the whole reading comes back as "could not
                    # tell". That is deliberate. The alternative - skipping the
                    # endpoint - would drop it out of the answer, which is the
                    # very thing the previous line guards against.
                    full_name = _friendly_name(device)
                    name = _key(full_name)
                    try:
                        quiet, gain = _endpoint_volume(device)
                        if quiet:
                            silent.add(name)
                        # Under the full name, so two ports of one model each
                        # keep their own reading instead of overwriting one
                        # another. gain_for() is what turns this back into an
                        # answer about a device the app wants to pulse.
                        gains[_plain(full_name)] = gain
                    except OSError:
                        # One endpoint refusing to answer must not throw away
                        # what the others said - a device being unplugged
                        # mid-enumeration is ordinary. It goes into its own
                        # set: calling it MUTED was wrong in the other
                        # direction, because it then dropped out again on the
                        # next good reading and looked like an un-mute.
                        #
                        # In `gains` it is None - "would not say" - rather
                        # than a made-up figure or no entry at all. A guess of
                        # 1.0 would be indistinguishable from a real full
                        # volume reading. And no entry would be worse than it
                        # looks: gain_for() would then fall back to the key and
                        # hand this device the reading of a twin of the same
                        # model, which may be turned right down - raising a
                        # pulse on a speaker at full volume until it is heard.
                        gains[_plain(full_name)] = None
                        unsure.add(name)
                        # And it is said out loud. For this one device both
                        # extras are off - no pulse when it is un-muted, no
                        # volume correction - while the log went on reporting
                        # ordinary pulses, so nothing anywhere said why it
                        # behaves differently from the rest. Once per device
                        # per fault, like every other message from a function
                        # that runs every SCAN_S; the set is cleared when the
                        # device answers again, so a fault that comes back is
                        # written again.
                        if name not in _quiet_endpoints:
                            _quiet_endpoints.add(name)
                            log(f"This output would not say how loud it is, "
                                f"so it gets no correction and no un-mute "
                                f"pulse: {name}")
                finally:
                    _release(device)
            # Anything that answered this time is allowed to complain again if
            # it stops answering later. Kept as a difference rather than
            # cleared outright, so a device that is STILL refusing does not
            # write its line on every scan. Keyed like the sets it is compared
            # against, which the attenuations are not - hence _key() here.
            _quiet_endpoints.difference_update({_key(n) for n in gains} - unsure)
            return silent, unsure, gains
        finally:
            _release(collection)
    finally:
        _release(enumerator)


def _default_endpoint():
    """Full name of the output Windows plays through, None when there is none.
    Raises on any other failure."""
    enumerator = ctypes.c_void_p()
    result = _ole32.CoCreateInstance(
        ctypes.byref(_CLSID_ENUMERATOR), None, _CLSCTX_ALL,
        ctypes.byref(_IID_ENUMERATOR), ctypes.byref(enumerator))
    if result != _S_OK:
        raise OSError(f"no device enumerator: 0x{result & 0xFFFFFFFF:08x}")
    try:
        device = ctypes.c_void_p()
        result = _slot(enumerator, 4, ctypes.c_long,
                       (ctypes.c_int, ctypes.c_int,
                        ctypes.POINTER(ctypes.c_void_p)))(
            enumerator, _E_RENDER, _E_MULTIMEDIA,
            ctypes.byref(device))                    # GetDefaultAudioEndpoint
        if result & 0xFFFFFFFF == _E_NOTFOUND:
            return None                              # no output at all
        if result != _S_OK:
            raise OSError(f"Core Audio call 4: 0x{result & 0xFFFFFFFF:08x}")
        try:
            return _plain(_friendly_name(device))
        finally:
            _release(device)
    finally:
        _release(enumerator)


_layout_trouble = None              # so one fault is not logged every scan


def audio_layout():
    """(names of the active outputs, name of the default one) straight from
    Windows, or None when it would not say.

    What the engine compares to find out whether the device list has to be
    read again. PortAudio can only do that by being restarted, and doing it
    every SCAN_S meant thousands of restarts a day - one of them ended the
    whole process with a stack overflow inside the audio library. Asking
    Windows restarts nothing.
    """
    global _layout_trouble
    answer = endpoint_state()
    if answer is None:
        return None                 # it says so in the log itself
    started = _ole32.CoInitializeEx(None, _COINIT_MULTITHREADED)
    try:
        layout = frozenset(answer[2]), _default_endpoint()
        _layout_trouble = None
        return layout
    except OSError as error:
        # The engine then re-reads the list every time, as it used to: that
        # finds the same things out, only the long way.
        if str(error) != _layout_trouble:
            _layout_trouble = str(error)
            log("Windows does not say which output is the default one, so the "
                f"device list is re-read every {Engine.SCAN_S} s: {error}")
        return None
    finally:
        if started in (_S_OK, _S_FALSE):
            _ole32.CoUninitialize()


def endpoint_state():
    """(silenced, would not say, gain per device), or None if nothing could be
    read at all.

    One look, three answers - because they come from the same walk over the
    endpoints and asking twice would let them disagree about the same device.

    Three answers per device for the mute, not two: muted, not muted, and could
    not tell. Folding the third into either of the others is wrong in both
    directions - calling it muted makes it look un-muted on the next good
    reading, and calling it audible pulses at it straight away. It gets its own
    set.

    None for the whole thing is not an empty set either. A failed read that
    answered "nothing is muted" would look exactly like every muted device
    being un-muted at once, and would fire a pulse at each of them the moment
    reading started working again.

    The keys come out of _key(), the same reduction the rest of the app pairs
    device names by. Measured here, Core Audio and PortAudio hand out the very
    same string for all four outputs, so the pairing is a formality - but the
    port number Windows writes into the name is not, and _key() drops it.
    """
    global _endpoint_problem
    started = _ole32.CoInitializeEx(None, _COINIT_MULTITHREADED)
    # RPC_E_CHANGED_MODE says this thread already lives in a different
    # apartment. COM works either way; it only must not be uninitialised here,
    # because this thread is not the one that set it up.
    #
    # In practice that is exactly what happens: PortAudio takes an apartment
    # of its own when refresh_devices() starts it, and the engine calls that
    # first, so the answer measured in the engine thread is RPC_E_CHANGED_MODE
    # and the CoUninitialize below never runs. The branch stays anyway - it is
    # what keeps this correct when called from a thread that has no COM yet
    # (checked from such a thread: the set comes back fine), and dropping it
    # would leak an apartment there.
    ours = started in (_S_OK, _S_FALSE)
    try:
        answer = _read_endpoints()
        _endpoint_problem = None        # back in working order; log the next fault
        return answer
    except Exception as error:      # any COM failure at all
        # Not silenced, and not repeated either: this runs every SCAN_S, so a
        # fault that stays would write a line every ten seconds. Only a message
        # that CHANGED is logged, compared as text - two exceptions with the
        # same wording are still different objects.
        text = f"{type(error).__name__}: {error}"
        if text != _endpoint_problem:
            log(f"Could not read what Windows does to the sound: {text}")
            _endpoint_problem = text
        return None
    finally:
        if ours:
            _ole32.CoUninitialize()


def periods(freq, duration):
    return duration * float(freq)


def gain_for(name, gains):
    """What Windows multiplies `name` by, or None when it cannot be said.

    `gains` comes from endpoint_state() and is keyed by the full endpoint name.
    Asked in two steps, and the order is the whole point:

      1. The FULL name. Two ports of one model differ only by the number
         Windows writes into the name, so this is the one question that can
         tell them apart - and the answer is then about the device being
         pulsed, not about its twin.
      2. Failing that, _key(), which drops the port number. This is not a
         nicety: the attenuations are read on one scan and the device list on
         another, so a speaker replugged in between is known to Core Audio
         under a name the pulse no longer uses. Without this step the
         correction would drop out for as long as that lasted.

    Step 2 only answers when every endpoint sharing the key read the SAME - one
    key with two different figures cannot say which belongs to this device, and
    correcting by the wrong one is the single thing this feature must never do
    (a speaker at full volume raised by its twin's -32 dB comes out audible).
    So it gives up and says so out loud: with the correction switched on and
    silently not happening, the pulse goes out at the setting itself, which on
    a slider turned down is inaudible - speakers sleep through it while the log
    reports pulse after pulse. That is not a hypothetical; it has happened, and
    the only sign of it anywhere was the missing "-> ... %" in the log.

    Said once per device per collision, like every other repeating message
    here, and forgotten again as soon as that device can be answered for. Said
    in the window as well, not only in the log: nothing else looks wrong while
    it lasts - the pulses keep going out - so nobody would open the log.

    A reading of None means the endpoint was there and would not say. For the
    device itself that is the answer - it is never swapped for a twin's figure.
    And under the key it stops the fallback as well: the one that would not
    say may be the very endpoint this device is, so the others cannot speak
    for it. Neither is a collision; the walk has already logged the refusal.

    No readings at all - Core Audio would not answer - decide nothing either
    way: a collision going on stays, rather than vanishing from the window and
    being logged a second time once the readings are back.
    """
    if not gains:
        return None
    plain = _plain(name)
    if plain in gains:
        answer = gains[plain]
    else:
        answer = None
        matches = {gain for other, gain in gains.items()
                   if _key(other) == _key(name)}
        if None in matches:
            return None
        if len(matches) == 1:
            answer = matches.pop()
        elif len(matches) > 1:
            if plain not in _collided_endpoints:
                _collided_endpoints[plain] = name
                log(texts.en("warn_twin", name=name))
            return None
    _collided_endpoints.pop(plain, None)
    return answer


def problems_to_show():
    """What the window lists: PROBLEMS, plus every collision still going on.

    The collisions are read off _collided_endpoints at the moment of drawing,
    not copied into PROBLEMS. The engine thread would otherwise rewrite a list
    the Tk thread writes to as well, and either could lose the other's line -
    a collision lost that way never came back, because it is only reported
    when it starts. list() of the values is a single call, so the engine
    changing the dict meanwhile cannot break the walk.
    """
    names = list(_collided_endpoints.values())
    return list(PROBLEMS) + [("warn_twin", {"name": name}) for name in names]


# The loudest pulse the correction below is allowed to build. Full scale, so
# nothing is thrown away: the point of the correction is to arrive at the
# speaker with the level the user chose, and anything less than the whole range
# would cap that before it had to be capped.
AMP_CEILING = 100.0


def corrected_amp(amp_percent, gain):
    """The amplitude to generate so the SPEAKER hears `amp_percent`.

    Windows attenuates the pulse exactly as it attenuates music. At a slider
    setting of a percent or two that leaves so little of it that the speakers
    can sleep straight through a pulse the app believes it sent - which is the
    whole reason this exists.

    `gain` is what Windows will multiply by (see _endpoint_volume). Dividing by
    it puts back exactly that much and no more, so the result never leaves the
    machine louder than the same setting would at full volume: a pulse the user
    cannot hear at 100 % stays inaudible at 10 %. That is the property that
    makes this safe to switch on, and it is worth keeping in mind before
    "improving" the arithmetic here.

    An unknown gain (None - the endpoint would not answer) leaves the setting
    alone rather than guessing. Capped at AMP_CEILING, which is reached when
    Windows is turned down so far that even full scale cannot make it up; the
    log says what really went out, so a capped pulse is visible rather than
    silently short.

    A gain above 1 would mean Windows making the pulse LOUDER, which it does
    not do - but dividing by it would quietly send less than the user asked
    for, so it is floored here rather than trusted to whoever measured it.
    This function is the only place the number turns into an amplitude, which
    makes it the right place to keep that from going wrong.
    """
    if not gain or gain <= 0.0:
        return float(amp_percent)
    return min(AMP_CEILING, float(amp_percent) / min(1.0, float(gain)))


def make_pulse(freq, amp_percent, duration, fade, samplerate):
    """One sine burst with raised-cosine edges, as float32 mono.

    Fewer than two periods is not a tone but a DC step for the speaker - the
    window warns about that; here the signal is generated as asked, because
    silently "fixing" the user's setting would hide the problem.
    """
    samples = max(2, int(round(duration * samplerate)))
    t = np.arange(samples) / samplerate
    wave = np.sin(2.0 * np.pi * float(freq) * t) * (float(amp_percent) / 100.0)

    fade_samples = min(int(round(fade * samplerate)), samples // 2)
    if fade_samples > 0:
        ramp = 0.5 * (1.0 - np.cos(np.pi * np.arange(fade_samples)
                                   / fade_samples))
        wave[:fade_samples] *= ramp
        wave[-fade_samples:] *= ramp[::-1]
    return wave.astype(np.float32)


# How much sound to keep queued ahead of the device.
#
# Left to itself, PortAudio takes WASAPI's shared-mode default, which came out
# at 22 ms here - and that is too little. The pulse crackled the whole way
# through, at every frequency and every volume, while music through the same
# speakers was clean; a device that cannot play a quiet 100 Hz tone would not
# manage music at all, so the speakers were never the problem. Nor was the
# signal: it is generated with the first and last sample at exactly zero, and
# the largest step between two samples measures -91 dBFS.
#
# Measured by ear against a 4 s tone on the same output: 22 ms crackles,
# 60 ms and up is clean. 100 ms is double the smallest clean size, to leave
# room for a machine that is busier than it was during the test, and is still
# nothing next to an interval counted in minutes.
BUFFER_S = 0.1

# Silence sent in the same stream before the pulse and after it.
#
# A pulse at the very edge of its stream clicked, every time. Told apart by
# ear, three tries each: the bare pulse clicked, silence alone did not, and the
# bare pulse clicked just the same while another stream kept the output
# running - so it is not the device starting up. With this silence on both
# sides the same pulse was clean. Which of the two edges clicks was not told
# apart, and a second is the length that was listened to, not the shortest one
# that would do.
QUIET_S = 1.0


def play(device, wave):
    """Play one pulse on one device. Raises on failure - the caller logs it.

    Returns (opening, writing, latency) in seconds. Those three go into the
    log, and they are there for one reason: a pulse can be reported as sent
    and still not be heard, and nothing else in the record tells the two
    apart. It has happened: the first pulse after a cold start was logged as a
    plain success, and it was the identical one an interval later that
    actually woke the speakers. PortAudio only ever answers for its own ring
    buffer, never for what left the machine (the same trap as the crackling,
    where underflow=False was true and meaningless), so the closest thing to
    evidence is how long the device took to get going. Written on every pulse,
    not only the suspect ones: a figure from a cold start means nothing
    without the ordinary ones next to it to compare against.
    """
    channels = device["channels"]
    # One write, so that nothing can slip in between the silence and the pulse.
    quiet = int(round(QUIET_S * device["samplerate"]))
    data = np.tile(np.pad(wave, quiet).reshape(-1, 1), (1, channels))
    with AUDIO_LOCK:
        started = time.monotonic()
        with sd.OutputStream(device=device["index"],
                             samplerate=device["samplerate"],
                             channels=channels, dtype="float32",
                             latency=BUFFER_S) as stream:
            opened = time.monotonic()
            stream.write(data)
            written = time.monotonic()
            # write() returns once the sound is IN the buffer, not once it has
            # been heard - up to stream.latency of it is still queued. Leaving
            # the "with" here would close the stream on top of it and cut the
            # pulse off mid-note, which is a click of its own: exactly what the
            # fade in make_pulse() exists to avoid. The real figure is asked of
            # the stream rather than assumed, because PortAudio hands out what
            # the device allows, not what was requested (100 ms asked, 110 ms
            # given on this machine).
            time.sleep(stream.latency + 0.05)
            return opened - started, written - opened, stream.latency


# ------------------------------------------------- how long the machine slept

_kernel32 = ctypes.windll.kernel32
_kernel32.GetTickCount64.restype = ctypes.c_ulonglong
_kernel32.GetTickCount64.argtypes = ()
_kernel32.QueryUnbiasedInterruptTime.restype = wintypes.BOOL
_kernel32.QueryUnbiasedInterruptTime.argtypes = (
    ctypes.POINTER(ctypes.c_ulonglong),)

# Said once, not every second: this runs on every turn of the engine loop.
_no_sleep_counter = False


def slept_since_boot():
    """Seconds the machine has spent asleep since it booted, or None.

    Windows keeps two counters since boot. GetTickCount64() is "biased" - it
    counts sleep and hibernation in - while QueryUnbiasedInterruptTime() does
    not, so what separates them IS the time spent asleep. Neither depends on
    which clock Python's time.monotonic() happens to sit on, which is the
    whole point: see check_for_a_break() for what went wrong without it.

    None when Windows will not say, which is not fatal - the caller has a
    second sign of a break and falls back on it.
    """
    global _no_sleep_counter
    unbiased = ctypes.c_ulonglong()
    try:
        answered = _kernel32.QueryUnbiasedInterruptTime(ctypes.byref(unbiased))
        biased_ms = _kernel32.GetTickCount64()
    except OSError as error:
        # Not swallowed: a wake-up noticed a whole interval late is exactly
        # the fault this function exists to prevent, so it is worth a line.
        if not _no_sleep_counter:
            log(f"Windows will not say how long the machine has slept: {error}")
            _no_sleep_counter = True
        return None
    if not answered:
        if not _no_sleep_counter:
            log("Windows will not say how long the machine has slept.")
            _no_sleep_counter = True
        return None
    _no_sleep_counter = False
    # ms and 100 ns units respectively, both counted from the same boot
    return biased_ms / 1000.0 - unbiased.value / 1e7


# ---------------------------------------------------------------- engine

class Engine(threading.Thread):
    """Sends the pulse. Everything it knows is read from CFG when it is
    needed, so a change in the window takes effect at the next pulse and no
    second copy of a setting can go stale."""

    # How long to wait after a pulse that went wrong, instead of the whole
    # interval. A USB dock is not back the instant the machine wakes up, and
    # waiting out the interval left the speakers asleep for five minutes over
    # something that fixed itself in seconds (seen in the log: a pulse failed
    # at 20:02 on a device that was ready again well before the next one at
    # 20:07). After these steps are used up it goes back to the interval - a
    # device that is gone for good must not fill the log with retries.
    RETRY_STEPS = (10, 20, 40, 60, 60, 60)

    # A gap this much bigger than the loop expected means the machine was
    # asleep rather than merely busy.
    BREAK_S = 60

    # How long after the FIRST pulse on an audio path that has only just come
    # up - a cold start, or a wake-up - to send another, and how many to send.
    #
    # Seen in a log: after a boot, a pulse that went out well over a minute
    # after the audio endpoints had come up was logged as a plain success with
    # the volume correction applied - yet the speakers stayed asleep, and the
    # next one, identical in every respect, woke them. The device being late
    # is ruled out by that: it had been ready for most of a minute and a half.
    # What is left is that the first stream on a path nothing has played on
    # since boot can be swallowed while Windows gets the device going, and
    # PortAudio reports success either way. The louder version of it shows up
    # in logs too: a first pulse after a break coming back "Invalid sample rate
    # [PaErrorCode -9997]".
    #
    # One follow-up turned out not to be enough. A pulse after a wake-up AND
    # its follow-up sixteen seconds later were both logged as successes with
    # the correction applied, and the speakers still had to be woken by
    # playing something audible a minute or two later. Two pulses cover
    # sixteen seconds; the path came up somewhere in the rest of the interval,
    # with nothing going out until it was over.
    #
    # That it is the path coming up, and not the pulse being too weak, was
    # settled by the very same pulse - 20 Hz, 0.4 s, 1 %, at the lowest volume
    # Windows offers - waking speakers that had been silent for most of an
    # hour, with the machine running normally throughout. Length of sleep is
    # therefore ruled out, and the failing cases have one thing in common: the
    # machine had just woken up. The logs say the same thing from the other
    # side - AUDCLNT_E_DEVICE_INVALIDATED errors land on pulses marked "after
    # a break", never during a normal run.
    #
    # Hence a minute of them instead of one. Sending a pulse costs nothing - it
    # is inaudible by design - so covering the minute is worth more than the
    # handful of log lines it leaves. Deliberately NOT tied to a diagnosis any
    # finer than that: what swallows the sound cannot be told apart from here,
    # and repeating covers every version of it.
    #
    # The window says "every FOLLOW_UP_S seconds for a minute": the seconds are
    # filled in from here, the minute is checked by test_logic.py - change one
    # of these and that check says the wording has to follow.
    FOLLOW_UP_S = 15
    FOLLOW_UPS = 4

    # How often to look for a speaker that has just been plugged in - or that
    # Windows has stopped muting. This one cannot run every second like the
    # rest of the loop: seeing a new device means restarting PortAudio,
    # measured at 52 ms on this machine (median of ten runs; an
    # earlier run of twelve gave 64 ms, so take it as "tens of milliseconds",
    # not as a constant). Every second would be 5 % of a core spent on an app
    # that is meant to be unnoticeable. Ten seconds is nothing next to an
    # interval counted in minutes, and costs about 0.5 %. Reading what Windows
    # does to the sound rides along with it and adds 6.6 ms.
    #
    # Since audio_layout() the restart happens only when Windows reports a
    # different set of outputs, so most scans cost the reading alone.
    SCAN_S = 10

    # After how many scans in a row a disagreement between the two lists of
    # outputs is taken as lasting - see a_device_needs_a_pulse().
    DISAGREE_SCANS = 6

    # How long quitting waits for the pulse that is going out. One output takes
    # up to 4 s, and right after a wake-up opening it alone took another 5; the
    # outputs after it are skipped. The window and the icon are gone by then.
    QUIT_WAIT_S = 10

    # How long no pulse is started after Windows has said that the session is
    # ending. It normally takes the app down within seconds.
    SESSION_END_S = 120

    def __init__(self):
        super().__init__(daemon=True)
        self.wake = threading.Event()   # settings changed / pulse now / quit
        self.stop = threading.Event()
        self.last_at = 0.0              # monotonic, 0 = nothing sent yet
        self.last_wall = None           # datetime of the last pulse
        self.count = 0
        # What went wrong last time, as (key, arguments) - NEVER as finished
        # sentences. A glued string keeps the language it was built in, so
        # after a switch the status line went on speaking the old one until
        # the next pulse, and for ever while the app was off or paused.
        # Rendered by error_text() at the moment it is shown.
        self.error_items = []
        # Whether that failure was only partial - some devices got the pulse
        # and some did not. "The last pulse could not be played" is a lie in
        # that case, and the user has no way to tell it from a total failure.
        self.partly = False
        # Wall clock, NOT monotonic: "pause for 15 minutes" means fifteen
        # minutes of real time. Whether the monotonic clock stands still
        # through a sleep is not something to rely on either way - it does on
        # some machines and not on others, see check_for_a_break() - and where
        # it does, a pause set on it came back from an overnight sleep with
        # its full length still to run. The clock that keeps running in every
        # case needs no correction afterwards - and nothing that the engine
        # thread and the window thread could overwrite for each other.
        self.paused_until = 0.0         # wall clock (time.time)
        self.pulse_now = False
        # How many pulses in a row went wrong. Drives the short retry below -
        # reset to zero the moment one gets through.
        self.retries = 0
        self.woke_up = False            # the machine was asleep, pulse now
        # How many more pulses are owed shortly, because the last cold one was
        # the first on an audio path that had only just come up. A count rather
        # than a deadline of its own: gap() is the single answer to "when is
        # the next pulse", so the window's countdown, the loop and the tray all
        # follow this without a second clock to disagree with. Zero means
        # nothing is owed, which is also why a plain `if` still reads right.
        self.follow_up = 0
        # Whether the app has been switched off or paused since it started. A
        # first pulse right after the start is cold - the machine may have just
        # booted - but one after switching on later is not: the machine ran.
        self.was_off = False
        # The wall clock and the monotonic clock drifting apart is what gives
        # a sleep away - see check_for_a_break().
        self.clock_gap = time.time() - time.monotonic()
        # How much sleep Windows had counted last time it was asked; the other
        # sign of a break, and the only one on a machine whose monotonic clock
        # counts sleep in. None until it answers - see slept_since_boot().
        # Not asked here: the engine is built on import, before the tests
        # redirect the log, and a refusal would land in the user's real one.
        # The first check_for_a_break() takes the first reading instead.
        self.slept = None
        self.playing_from = 0.0         # monotonic, 0 = nothing is playing now
        self.playing_span = 0.0         # how long the burst being played takes
        # Which target devices were present the last time the list was read,
        # by the same key targets() matches on. None means "never looked yet",
        # which is not the same as "none were there": at start-up everything
        # would count as newly plugged in, and the pulse start-up sends anyway
        # would go out twice. The first scan only fills this in.
        self.seen = None
        # Which of those devices Windows was silencing - muted, or turned all
        # the way down. None means the same as above: never looked, or Core
        # Audio would not say. Either way the next look only fills it in, so a
        # device that was muted all along does not earn a pulse for it.
        self.muted = None
        # How much of the pulse Windows lets through, per full endpoint name,
        # from the same look that filled `muted` in. Asked through gain_for(),
        # which is where the full name and the key are tried in that order. A
        # device it cannot answer for has no known attenuation, which is not
        # the same as none: corrected_amp() leaves the setting alone rather
        # than inventing a figure.
        self.gains = {}
        self.scanned_at = 0.0           # monotonic, when the list was last read
        # What audio_layout() and the choice of speakers looked like when the
        # scan last re-read the list. None = re-read it next time.
        self.layout = None
        # The disagreement between Windows' list of outputs and the library's
        # that the last scans found, and how many of them in a row.
        self.disagreement = None
        self.disagreed = 0
        # Windows is ending the session: nothing is started before this moment
        # (monotonic, 0 = it is not). Not the same as `stop`, which is for good
        # - see run_goes_on().
        self.held_until = 0.0

    # --- what the window and the tray ask about ------------------------

    def interval(self):
        return max(10, int(CFG.get("interval_s", 180)))

    def follow_ups(self):
        """How many backing pulses a cold pulse owes - 0 when switched off.

        The setting is read here and nowhere else, so it cannot come to mean
        one thing in the wake-up branch and another in the device scan.

        Switching it off part way through a run of them lets the ones already
        owed go out - at most a minute of inaudible pulses. Clearing the debt
        as well would mean the switch reaching into gap(), and "when is the
        next pulse" has exactly one answer on purpose.
        """
        return self.FOLLOW_UPS if CFG.get("repeat_after_wake", True) else 0

    def gap(self):
        """How long to wait after the last pulse before sending another.

        Normally the interval the user chose. Two things shorten it, and the
        shorter of them wins - both exist to stop the speakers being left
        asleep, so the one that gets back to them sooner is the right answer:

        - a pulse that went wrong waits one of RETRY_STEPS instead, so a
          device that is only a few seconds late - a dock coming back after a
          wake-up, an output the system has yet to re-register - is caught
          straight away rather than one whole interval later.
        - a pulse that was the first on an audio path which had only just come
          up owes FOLLOW_UPS more, one every FOLLOW_UP_S, whether it reported
          success or not: success there is not proof that anything was heard.

        Never longer than the interval either way: at 30 s the 60 s retry step
        would push the pulse further away than doing nothing at all.
        """
        wait = self.interval()
        if self.error_items:
            step = self.retries - 1
            if 0 <= step < len(self.RETRY_STEPS):
                wait = min(self.RETRY_STEPS[step], wait)
            # out of range: it is not coming back on its own, so the interval
        if self.follow_up:
            # Counted from when the last pulse STARTED, while last_at is when
            # it ended: with the silence around it a pulse takes seconds per
            # output, and "every fifteen seconds" had become every eighteen.
            # The planned length, not the measured one - an output that took a
            # minute to open must not be answered by pulses back to back.
            wait = min(max(1.0, self.FOLLOW_UP_S - self.playing_span), wait)
        return wait

    def paused(self):
        return max(0.0, self.paused_until - time.time())

    def due_in(self):
        """Seconds to the next pulse (None when nothing is scheduled)."""
        if not CFG.get("active", True):
            return None
        if self.paused():
            return None
        if not self.last_at:
            return 0
        return max(0.0, self.last_at + self.gap() - time.monotonic())

    def playing(self):
        """(seconds already played, whole length) of the burst going out right
        now, or None when nothing is playing.

        Both numbers are worked out from the clock at the moment they are
        asked for, so the bar in the window cannot show a value that has gone
        stale - and nobody has to remember to reset anything.
        """
        started, span = self.playing_from, self.playing_span
        if not started or span <= 0:
            return None
        return min(span, max(0.0, time.monotonic() - started)), span

    def error_text(self):
        """The reason the last pulse went wrong, in the window's language.

        Rendered on every read, never kept: this is the one place the keys in
        error_items become a sentence, so the text cannot be left behind in
        the language it happened to be built in.
        """
        if not self.error_items:
            return None
        return "\n".join(tx(key, **kw) for key, kw in self.error_items)

    def state(self):
        if not CFG.get("active", True):
            return "off"
        if self.paused():
            return "paused"
        if self.error_items:
            return "partial" if self.partly else "error"
        return "ok"

    # --- the work itself ------------------------------------------------

    def send(self, reason=""):
        """One pulse to every configured device. Returns an error text or None.

        The device list is re-read first: the user can plug the speakers into
        another port or switch the Windows default output while we run, and
        PortAudio would otherwise keep handing out its start-up snapshot.

        Under the lock from that reading to the last output. A device is
        played by its position in the list, so a list re-read between two
        outputs could send the second pulse somewhere else altogether.
        """
        with AUDIO_LOCK:
            return self._send(reason)

    def reread_devices(self):
        """refresh_devices(), noting when no output could be reached at all.

        Everything counts as unplugged while the library is down, whoever
        brought it down: each speaker then gets its pulse as a new arrival -
        at once, not whenever the interval happens to run out. A library that
        runs and only would not stop is different. Nothing went away, and
        greeting the speakers again at every scan would never end.
        """
        with AUDIO_LOCK:
            was_down = not sd._initialized
            worked = refresh_devices()
            if was_down or not sd._initialized:
                self.seen = set()
        if not worked:
            self.layout = None      # look again at the next scan
        return worked

    def leaving(self):
        """Is the app on its way out? No other output is started then."""
        return self.stop.is_set() or bool(self.held_until)

    def hold_still(self):
        """Windows is ending the session, and may be gone any moment."""
        self.held_until = time.monotonic() + self.SESSION_END_S
        self.wake.set()

    def note(self, line):
        """log(), unless the end of the run is already in there. Windows can
        end the session in the middle of a pulse, and its line would then
        follow the "Ended" that closes the run."""
        with _LOG_LOCK:
            if not _ended:
                log(line)

    def _send(self, reason):
        self.reread_devices()
        chosen, missing = targets(read_outputs())
        # The list has just been read, so the watch for newly plugged-in
        # devices starts again from here. Without this, a device that arrived
        # between two scans and got THIS pulse would still look new at the
        # next scan and earn a second one.
        before, self.seen = (self.seen,
                             {_key(device["name"]) for device in chosen})
        if self.seen != before:
            # The scan goes by its picture of the outputs, and this list is
            # newer: a speaker missing just now and back before the next scan
            # would leave that picture unchanged and never count as arrived.
            self.layout = None
        # The mute watch is brought up to date for exactly the same reason: a
        # device un-muted between two scans got THIS pulse, and would still
        # look newly audible at the next scan and earn a second one.
        self.note_the_mute(self.seen)
        self.scanned_at = time.monotonic()
        # Kept as (key, arguments) rather than as finished sentences: the same
        # problem has to reach the window in the user's language and the log in
        # English, and rendering it twice from one list is the only way the two
        # cannot drift apart.
        problems = [("err_device_gone", {"name": name}) for name in missing]
        # "Nothing is selected" only when nothing really is. A device that is
        # merely unplugged already says so in err_device_gone, and printing
        # both at once told the user two contradictory things - the first of
        # them untrue.
        if not chosen and not missing:
            problems.insert(0, ("err_no_device", {}))
        played = []
        # How long the whole burst takes. The devices are played one after
        # another, so it is the sum - the window draws a bar for exactly this
        # long, and the pulse is inaudible on purpose, so that bar is the only
        # sign the user gets that anything happened at all.
        duration = float(CFG.get("duration_s", 0.4))
        # BUFFER_S is part of it: the sound does not start when write() is
        # called, it starts once the buffer has filled, and play() waits for
        # that same buffer to drain before closing. Counting only the duration
        # left the bar finished while the speaker was still sounding. The
        # silence on both sides of the pulse counts for the same reason.
        self.playing_span = ((QUIET_S + duration + QUIET_S + BUFFER_S)
                             * len(chosen))
        self.playing_from = time.monotonic()
        asked = float(CFG.get("amp_percent", 1.0))
        # What each device was really given. Only filled in when the correction
        # actually changed something, so the log can say so without having to
        # work it out again from settings that may have moved on since.
        raised = []
        # (opening, writing, latency) per device that played - see play().
        measured = []
        skipped = []
        try:
            for position, device in enumerate(chosen):
                if self.leaving():
                    # quitting: finish one output, start no more
                    skipped = [one["name"] for one in chosen[position:]]
                    break
                amp = asked
                if CFG.get("amp_correction", False):
                    # Per device, not once for the pulse: the volume slider is
                    # a property of the endpoint, so two chosen speakers can
                    # need entirely different corrections.
                    amp = corrected_amp(asked,
                                        gain_for(device["name"], self.gains))
                    if amp != asked:
                        raised.append(amp)
                wave = make_pulse(CFG.get("freq_hz", 20),
                                  amp,
                                  duration,
                                  CFG.get("fade_s", 0.05),
                                  device["samplerate"])
                try:
                    measured.append(play(device, wave))
                    played.append(device["name"])
                except Exception as error:      # PortAudioError and friends
                    problems.append(("err_play", {"name": device["name"],
                                                  "error": error}))
            if self.leaving() and len(skipped) == len(chosen):
                # Not even tried, so nothing to record. That includes a chosen
                # speaker which is not connected: with the app on its way out
                # it is no failed pulse.
                return None
            # A collision is only kept for a device this pulse still asked
            # gain_for() about. With the correction off, or the speaker no
            # longer chosen, nothing would ever clear it from the window.
            asked_now = ({_plain(device["name"]) for device in chosen}
                         if CFG.get("amp_correction", False) else set())
            for plain in list(_collided_endpoints):
                if plain not in asked_now:
                    _collided_endpoints.pop(plain, None)
            self.last_at = time.monotonic()
            self.last_wall = datetime.now()
            self.count += 1
            self.error_items = problems
            self.partly = bool(played) and bool(problems)
            # Set next to error_items on purpose: gap() reads both, and the
            # two drifting apart would either retry for ever or not at all.
            self.retries = self.retries + 1 if problems else 0
            # Three outcomes, not two. "Some of them played" used to be logged
            # as though nothing had - twenty lines that read like twenty
            # failures, about pulses that were going out the whole time. The
            # window, the bar and the tray icon had all learned to tell a
            # partial failure from a total one; the log was the one output left
            # behind, because it was the one nobody was looking at.
            #
            # Driven by self.partly, the same flag the other three read, so
            # there is one answer to "did anything play" rather than four.
            # The volume in the log is what LEFT the machine, not only what was
            # asked for. With the correction on those are different numbers,
            # and the asked-for one alone would make a pulse that went out at
            # full scale look like the 1 % in the settings - exactly the kind
            # of gap between the record and the event that sent the last
            # investigation the wrong way. Both are shown: the setting, and
            # what it became (a range when the devices needed different
            # corrections).
            volume = f"{asked} %"
            if raised:
                low, high = min(raised), max(raised)
                volume += (f" -> {low:.3g} %" if low == high
                           else f" -> {low:.3g}-{high:.3g} %")
            settings = f"({CFG.get('freq_hz')} Hz, {volume}, {duration} s)"
            # How the device behaved, not how it was asked to. Opening and
            # writing are summed because the devices play one after another;
            # the latency is what PortAudio granted, shown as a range when
            # they differed. Only where something played - the failure line
            # has nothing to measure.
            if measured:
                opening = sum(one[0] for one in measured)
                writing = sum(one[1] for one in measured)
                low = min(one[2] for one in measured)
                high = max(one[2] for one in measured)
                shown = (f"{low:.3f}" if low == high
                         else f"{low:.3f}-{high:.3f}")
                settings += (f" [open {opening:.2f} s, write {writing:.2f} s,"
                             f" latency {shown} s]")
            trouble = "; ".join(tx_en(key, **kw) for key, kw in problems)
            left_out = (f" | quitting, not sent to: {', '.join(skipped)}"
                        if skipped else "")
            if self.partly:
                self.note(f"Pulse{reason} -> {', '.join(played)} {settings}"
                          f" | problems: {trouble}{left_out}")
            elif problems:
                self.note(f"Pulse{reason}: {trouble}{left_out}")
            else:
                self.note(f"Pulse{reason} -> {', '.join(played)} {settings}"
                          f"{left_out}")
        finally:
            # Cleared only here, with the record of the pulse already complete:
            # the bar asks error_text() the moment it stops moving, and would
            # otherwise show the previous pulse's verdict for a frame.
            self.playing_from = 0.0
        return self.error_text()

    def check_for_a_break(self):
        """Notice that the machine was asleep, and ask for a pulse at once.

        Waiting for the countdown to run out does not work, and a pulse that
        goes out late is only half the damage: the minute of backing pulses in
        run() hangs off the wake-up being recognised AS one, so a break that
        goes unnoticed costs the speakers the very pulses meant to catch the
        audio path coming back up.

        Two signs are watched, because which of them shows up depends on the
        machine, and each is blind exactly where the other is not:

        - the wall clock drifting ahead of time.monotonic(). That is the sign
          where monotonic stands still through the sleep, which is what the
          machine this was first written on did: after twelve hours of standby
          the engine believed a couple of minutes had passed.
        - Windows' own count of time spent asleep going up (slept_since_boot).
          That is all that is left where monotonic counts the sleep IN, and it
          does: on one machine monotonic, perf_counter, QPC and GetTickCount64
          all read the same on that same machine, 31 703 s of standby
          included. The drift was zero, three wake-ups in a row went
          unnoticed, and the speakers stayed asleep with nothing in the log to
          show for it - the pulse still went out on the interval, so the log
          said "(after a break)" as usual.

        A clock put back by hand (drift the other way) is ignored; a pulse too
        many would be harmless anyway, a missing one is the whole problem. The
        drift cannot tell a sleep from the clock being put FORWARD by more than
        a minute (a time server correcting a badly wrong clock) - a pulse that
        was not due, and as it counts as a wake-up, the minute of repeats after
        it: five in all while the repeats are on. That is the price of
        catching every real sleep.
        Nothing else is decided here: the pause runs on the wall clock and
        needs no correcting.

        Runs in the engine thread, and touches only what that thread owns.
        """
        gap = time.time() - time.monotonic()
        drift = gap - self.clock_gap
        self.clock_gap = gap

        slept = slept_since_boot()
        # None on either side means there is nothing to compare yet - Windows
        # has not answered, this time or at all - and NOT that no sleep
        # happened. The reading is kept whenever it comes, so time asleep
        # while it was quiet is counted in at the next answer rather than lost
        # - unless the drift has caught that sleep already, see below.
        dozed = (slept - self.slept
                 if slept is not None and self.slept is not None else 0.0)
        if slept is not None:
            self.slept = slept

        if not self.last_at:
            return
        if drift > self.BREAK_S:
            self.woke_up = True
            # last_at is on the same standing-still clock, so after the sleep
            # it looks far more recent than it is: the window would say "last
            # pulse 63 s ago (22:04)" at five in the morning, because the age
            # comes from the monotonic clock and the time next to it from the
            # wall clock. Moving it back by the drift makes the age real
            # again - and the countdown along with it.
            self.last_at -= drift
            # Windows quiet just now would count this same sleep in at its
            # next answer and report the wake-up a second time. Forgetting its
            # old reading makes that answer a fresh start instead.
            if slept is None:
                self.slept = None
        elif dozed > self.BREAK_S:
            # Nothing to put right in this branch, and that is the difference
            # between the two: a monotonic clock that counted the sleep in has
            # already aged last_at by every second of it. Moving it back here
            # as well would age the last pulse twice over.
            self.woke_up = True

    def a_device_needs_a_pulse(self):
        """(why a chosen speaker should be pulsed right now, is it cold), or
        None.

        The second half is what the follow-up in run() reads, and it is
        answered HERE rather than worked out from the first half, because the
        first half is a line of log text. Deciding on the wording of a message
        is how the two quietly come apart the day somebody rephrases it.

        Two things make one reachable again without any pulse being due, and
        both leave it asleep until the next one:

        - it gets plugged in. On a machine that has been running for a while
          that used to buy silence for up to a whole interval - fifteen minutes
          at the longest setting - with the speakers asleep for the entire time
          the machine was on without them.
        - Windows stops silencing it. A muted output takes the pulse and plays
          nothing, so the speakers fall asleep behind a mute exactly as they
          would with the app switched off. Volume back off zero counts too.

        Only what became REACHABLE counts. A device going away is the
        unplugging itself and cannot be reached anyway; a device being muted
        is nothing to send to either.

        Both answers are worked out before either is acted on, so the one that
        does not fire still leaves its watch up to date - otherwise a speaker
        that arrived un-muted would pulse for arriving, and then a second time
        at the next scan for being audible.

        Runs at most every SCAN_S - the loop itself ticks once a second - and
        restarts PortAudio only when Windows reports other outputs than last
        time. Runs in the engine thread, like send().
        The text it returns goes into the log, which is English whatever the
        window speaks.
        """
        now = time.monotonic()
        if now - self.scanned_at < self.SCAN_S:
            return None
        self.scanned_at = now
        layout = audio_layout()
        if layout is not None:
            layout += (tuple(CFG.get("devices", [])),
                       bool(CFG.get("use_default_device", True)))
        # The library being down is a reason as well, and Windows does not
        # report it. The window restarts it too ("Reload the list of devices").
        if (layout is None or self.seen is None or layout != self.layout
                or not sd._initialized):
            with AUDIO_LOCK:
                worked = self.reread_devices()
                devices = read_outputs()
                here = {_key(device["name"]) for device in targets(devices)[0]}
            settled = (worked and layout is not None and
                       self.settled(layout, {_plain(device["name"])
                                             for device in devices}))
            self.layout = layout if settled else None
        else:
            here = set(self.seen)
        arrived, self.seen = self.seen, here
        was_quiet = self.note_the_mute(here)
        if arrived is not None and here - arrived:
            # Not "a device was connected": the set also grows when the user
            # ticks a speaker that was plugged in all along. The pulse is right
            # either way - that speaker is not being kept awake yet - but the
            # log is the only record of what really happened, and a line
            # blaming a USB event that never took place sends the next
            # investigation the wrong way.
            #
            # Cold: a speaker that has just been plugged in brings its audio
            # path up with it, exactly like a machine that has just booted.
            # The pulse can be swallowed by the device getting going and still
            # be reported as sent, so it gets the same backing pulses - see
            # FOLLOW_UP_S.
            return " (a new device to keep awake)", True
        # Intersected with what is still HERE, and that is not a detail. The
        # muted set only ever holds devices that are present, so a muted
        # speaker being unplugged drops out of it exactly like one being
        # un-muted - and reading that as "it became audible" pulses at a device
        # that has just gone, while send() reports it missing in the same
        # breath. The log would then say the opposite of what happened, which
        # is the one thing it is there to prevent.
        if was_quiet and (was_quiet - self.muted) & here:
            # NOT cold: the device was there the whole time and Windows was
            # only refusing to let the sound out. Nothing underneath it has
            # just started, so there is nothing for a second pulse to catch.
            return " (a device is audible again)", False
        return None

    def settled(self, layout, listed):
        """Is there no need to read the list again until Windows reports a
        change? `listed` is what the audio library names, `layout` what
        audio_layout() does.

        Only when both name the same outputs. A device Windows already knows
        and the library does not yet - or the other way round - is looked at
        again next time.

        But not for ever: where the two never agree, that would restart the
        library every SCAN_S again, which is what audio_layout() is there to
        avoid. The same disagreement DISAGREE_SCANS times in a row is a
        property of the machine, not a device on its way - said once, and
        taken as it is. A pulse re-reads the list in any case.
        """
        if listed == layout[0]:
            self.disagreement, self.disagreed = None, 0
            return True
        found = (layout, frozenset(listed))
        self.disagreed = self.disagreed + 1 if found == self.disagreement else 1
        self.disagreement = found
        if self.disagreed == self.DISAGREE_SCANS:
            def names(some):
                return ", ".join(sorted(some)) or "nothing"
            log("Windows and the audio library do not list the same outputs. "
                f"Only Windows: {names(layout[0] - listed)}. Only the library: "
                f"{names(listed - layout[0])}. The list is read again when "
                "Windows reports a change and before every pulse.")
        return self.disagreed >= self.DISAGREE_SCANS

    def note_the_mute(self, present):
        """Update the mute watch for `present`. Returns what it held before.

        The one place the watch is written, so the scan and send() cannot
        disagree about it. Returns None when nothing could be read - and in
        that case the watch is LEFT ALONE rather than emptied: throwing it away
        would lose an un-mute that happened while the reading was broken, and
        the next scan would quietly fill the watch in again as though the
        device had been audible all along.

        A device that would not answer keeps whatever was known about it, which
        is what makes (before - self.muted) mean "became audible" and nothing
        else. Only a device that was known muted and is now known not to be
        drops out of the set.
        """
        answer = endpoint_state()
        if answer is None:
            # The mute watch is kept (see above), the attenuations are NOT.
            # They are not a watch for a change; they are a measurement used
            # the moment a pulse goes out, and one nobody has been able to
            # check since is worse than none - correcting by it would raise the
            # pulse on the strength of a reading that may be minutes stale.
            # Empty means "unknown", which corrected_amp() leaves alone.
            self.gains = {}
            return None
        silenced, could_not_tell, gains = answer
        # Replaced outright, never merged, for the same reason: a device that
        # dropped out of the answer has no attenuation any more.
        self.gains = gains
        known = self.muted or set()
        before, self.muted = self.muted, ((present & silenced)
                                          | (present & could_not_tell & known))
        return before

    def trouble(self, error):
        """Something in the loop threw. Show it - never let it end the thread.

        An unhandled error here used to take the whole engine with it, and
        silently: error_items stays empty, so state() goes on answering "ok",
        the icon stays green and the window keeps promising "Keeping the
        speakers awake" while nothing is sent ever again. Catching it turns
        that into the opposite - the status card, the tray colour and the log
        all say what happened.

        The error is kept as a key and arguments like every other problem, so
        it reaches the window in the user's language and the log in English.
        It counts as a failed pulse as well: the retry steps then try again
        within seconds, and give up on their own if it keeps happening.

        Not silenced: the same fault would repeat every second, so only a
        message that CHANGED is written to the log. The text is compared, not
        the exception object - two exceptions with identical messages are
        still different objects, and comparing those would log every second.
        """
        text = f"{type(error).__name__}: {error}"
        item = ("err_engine", {"error": text})
        if self.error_items != [item]:
            self.note(f"Engine error: {text}")
        self.error_items = [item]
        self.partly = False
        self.retries = min(self.retries + 1, len(self.RETRY_STEPS) + 1)

    def run(self):
        while not self.stop.is_set():
            if self.held_until:
                if time.monotonic() < self.held_until:
                    self.wake.wait(timeout=1.0)
                    self.wake.clear()
                    continue
                self.held_until = 0.0
                run_goes_on()
            attempted = False       # did this turn try a scheduled pulse?
            try:
                self.check_for_a_break()
                due = self.due_in()
                if self.pulse_now:
                    self.pulse_now = False
                    self.send(" (manual)")
                elif due is None:
                    # switched off or paused - and a break noticed meanwhile is
                    # dropped rather than kept for whenever it is switched on
                    self.woke_up = False
                    # The device scan is dropped for the same reason: speakers
                    # plugged in - or un-muted - while the app was off are not
                    # news worth a pulse the second it comes back. Forgetting
                    # both lists makes the next scan fill them in silently.
                    self.seen = None
                    self.muted = None
                    # And the attenuations with them: they describe a moment,
                    # and by the time this is switched back on the slider may
                    # have been anywhere. send() reads them fresh anyway.
                    self.gains = {}
                    # Pulses owed before the app was switched off are dropped
                    # as well. They exist to back up ONE pulse that has just
                    # gone out; firing them whenever the app comes back would
                    # make them pulses of their own, out of any context.
                    self.follow_up = 0
                    self.was_off = True
                elif self.woke_up or due <= 0:
                    # Being very late means the process was frozen - the
                    # machine was asleep. The speakers slept through it too,
                    # so the pulse right now is exactly what is needed; it is
                    # only worth a note in the log.
                    late = (time.monotonic() - self.last_at - self.gap()
                            if self.last_at else 0)
                    after_a_break = self.woke_up or late > 60
                    # Is this pulse the first one on an audio path that has
                    # only just come up? Either nothing has been sent at all
                    # since the app started switched on - and on a machine that
                    # has just booted the sound device came up seconds ago - or
                    # the machine has been asleep and everything below it had
                    # to start again. Worked out BEFORE send(), which is what
                    # sets last_at.
                    #
                    # The sleep is told by woke_up, the clock jump, and NOT by
                    # being late. Late also happens with the machine running
                    # the whole time - a pause that has ended, the app switched
                    # back on, the interval shortened - and there nothing below
                    # the app has restarted, so a minute of backing pulses
                    # would have nothing to catch. That includes an app that
                    # started switched off and was switched on later, which is
                    # why the first pulse alone is not enough (was_off).
                    cold = self.woke_up or not (self.last_at or self.was_off)
                    self.woke_up = False
                    owed = self.follow_up
                    # A cold pulse starts the whole minute over; any other one
                    # is itself a repayment, so it takes the debt down by one -
                    # which is also why a follow-up cannot raise a debt of its
                    # own and pulse every fifteen seconds for ever. max() and
                    # not a bare subtraction: `owed` is never above FOLLOW_UPS,
                    # but writing it this way means a cold pulse in the middle
                    # of a run of them cannot shorten the cover.
                    #
                    # Settled BEFORE send(), not after it. send() can throw -
                    # re-reading the device list straight after a wake-up is
                    # exactly where it would - and the debt must survive that:
                    # woke_up is already down, so the next turn is no longer
                    # cold and could never set it again. The failed attempt
                    # counts as one of the pulses; the rest still go out.
                    self.follow_up = (max(self.follow_ups(), owed) if cold
                                      else max(0, owed - 1))
                    if after_a_break:
                        reason = " (after a break)"
                    elif owed:
                        # Named in the log on purpose: two pulses fifteen
                        # seconds apart would otherwise read like a fault, and
                        # this line is the only place the second one is
                        # explained.
                        reason = " (again, the first one may not have been heard)"
                    else:
                        reason = ""
                    attempted = True
                    self.send(reason)
                elif (news := self.a_device_needs_a_pulse()):
                    reason, cold = news
                    # max() and not a plain assignment: an un-mute is not cold
                    # and must not cancel pulses still owed to an earlier one.
                    # Only the pulse branch above pays that debt down, and only
                    # being switched off throws it away. Before send(), for the
                    # reason given in the branch above: a send() that throws
                    # must not take the backing pulses down with it.
                    self.follow_up = (max(self.follow_ups(), self.follow_up)
                                      if cold else self.follow_up)
                    self.send(reason)
            except Exception as error:
                # Deliberately everything: this is the last line before the
                # thread dies, and a dead engine is invisible to the user.
                if attempted:
                    # A scheduled pulse that threw is a failed pulse like any
                    # other, so it is timed like one. Left untimed, a pulse
                    # overdue after a sleep stayed overdue: it was tried again
                    # every second, bypassing the retry steps, and each try
                    # paid one backing pulse off - the minute was burnt in
                    # seconds. Only here, not for every error: a device scan
                    # that keeps throwing must not push the pulse away for ever.
                    self.last_at = time.monotonic()
                self.trouble(error)
            # Waking up at least once a second keeps the countdown in the
            # window honest and picks up a changed interval straight away.
            self.wake.wait(timeout=1.0)
            self.wake.clear()

    def request_pulse(self):
        if CRASH:
            # A test copy (--crash) is live in the tray for a few seconds; a
            # click there must not play anything on the user's speakers.
            log("Test run: no pulse on request.")
            return
        self.pulse_now = True
        self.wake.set()

    def pause(self, minutes):
        self.paused_until = time.time() + minutes * 60 if minutes else 0.0
        log(f"Paused for {minutes} min." if minutes else "Pause cancelled.")
        self.wake.set()


ENGINE = Engine()


# ------------------------------------------------------- start at logon

TASK_NAME = APP_NAME
RESTART_CHECK_MIN = 5    # how often the task makes sure the app is running
_autostart = None        # remembered state, so schtasks is not run over and over
_autostart_at = 0.0


def _quiet(command):
    """Run a command without a console window flashing up."""
    try:
        v = subprocess.run(command, shell=True, capture_output=True, text=True,
                           creationflags=0x08000000)   # CREATE_NO_WINDOW
        return v.returncode == 0
    except Exception as error:
        # Still "no" to the caller, but not a silent one: a command that could
        # not even start reads exactly like a task that is not there.
        log(f"Could not run {command}: {error}")
        return False


def _launch_parts():
    """Return (program, arguments) used to start the app.

    The packaged build starts directly; from source it goes through
    pythonw.exe so that no console window flashes up.
    """
    if getattr(sys, "frozen", False):
        return str(sys.executable), ""
    pyw = Path(sys.executable).with_name("pythonw.exe")
    return str(pyw if pyw.exists() else sys.executable), str(HERE / "keep_alive.py")


def _create_task():
    """Register the logon task in Task Scheduler from XML.

    Why XML and not a plain schtasks command: that one only covers the basics.
    Here we also need a restart after a crash and, most importantly, the
    REMOVAL of the limit after which Windows kills the task on its own
    (3 days by default) - that can only be set this way.

    WakeToRun stays false: this app must never be a reason for the computer to
    wake up.

    The second trigger starts the app again every few minutes. The restart
    after a crash covers only a copy the task itself started; one started by
    the installer or by hand is unknown to it, and would stay down until the
    next logon. A trigger of its own, because a repetition hung on the logon
    trigger only begins at the NEXT logon - and the task is always created
    after one. Starts that find the app running, or quit by the user, end at
    once - see startup.py.

    The logon trigger carries NO delay. It used to wait 30 seconds, which is
    30 seconds of silence at every logon - and the speakers have been asleep
    since the machine was switched off, so that is exactly the moment they
    need the pulse. Starting the moment the desktop appears is safe because a
    pulse that arrives before the audio device is ready is retried within
    seconds now (see Engine.RETRY_STEPS) instead of a whole interval later.
    """
    program, arguments = _launch_parts()
    arguments = (f'"{arguments}" ' if arguments else "") + "--scheduled"
    first_check = (datetime.now() + timedelta(minutes=RESTART_CHECK_MIN)
                   ).strftime("%Y-%m-%dT%H:%M:%S")
    user = (os.environ.get("USERDOMAIN", "") + "\\"
            + os.environ.get("USERNAME", "")).strip("\\")
    e = xml_escape
    xml = f"""<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.4" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo>
    <Description>Keeps powered speakers from falling asleep.</Description>
  </RegistrationInfo>
  <Triggers>
    <LogonTrigger>
      <Enabled>true</Enabled>
      <UserId>{e(user)}</UserId>
    </LogonTrigger>
    <TimeTrigger>
      <Enabled>true</Enabled>
      <StartBoundary>{first_check}</StartBoundary>
      <Repetition>
        <Interval>PT{RESTART_CHECK_MIN}M</Interval>
        <StopAtDurationEnd>false</StopAtDurationEnd>
      </Repetition>
    </TimeTrigger>
  </Triggers>
  <Principals>
    <Principal id="Author">
      <UserId>{e(user)}</UserId>
      <LogonType>InteractiveToken</LogonType>
      <RunLevel>LeastPrivilege</RunLevel>
    </Principal>
  </Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <AllowHardTerminate>true</AllowHardTerminate>
    <StartWhenAvailable>true</StartWhenAvailable>
    <RunOnlyIfNetworkAvailable>false</RunOnlyIfNetworkAvailable>
    <IdleSettings>
      <StopOnIdleEnd>false</StopOnIdleEnd>
      <RestartOnIdle>false</RestartOnIdle>
    </IdleSettings>
    <AllowStartOnDemand>true</AllowStartOnDemand>
    <Enabled>true</Enabled>
    <Hidden>false</Hidden>
    <RunOnlyIfIdle>false</RunOnlyIfIdle>
    <DisallowStartOnRemoteAppSession>false</DisallowStartOnRemoteAppSession>
    <UseUnifiedSchedulingEngine>true</UseUnifiedSchedulingEngine>
    <WakeToRun>false</WakeToRun>
    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit>
    <Priority>7</Priority>
    <RestartOnFailure>
      <Interval>PT1M</Interval>
      <Count>3</Count>
    </RestartOnFailure>
  </Settings>
  <Actions Context="Author">
    <Exec>
      <Command>{e(program)}</Command>
      <Arguments>{e(arguments)}</Arguments>
      <WorkingDirectory>{e(str(HERE))}</WorkingDirectory>
    </Exec>
  </Actions>
</Task>"""
    path = DATA / "_task.xml"
    try:
        # schtasks reads the XML as UTF-16, anything else is rejected
        path.write_text(xml, encoding="utf-16")
        return _quiet(f'schtasks /Create /F /TN "{TASK_NAME}" /XML "{path}"')
    except OSError as error:
        log(f"Could not prepare the task: {error}")
        return False
    finally:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            # Swallowed on purpose, and the only such case here: schtasks has
            # already read the file and the task either exists or does not -
            # that verdict is the return value above. A leftover _task.xml in
            # our own data folder changes nothing for the user, and a warning
            # about it would point at a problem that is not one.
            pass


def autostart_enabled(refresh=False):
    """Does the app start at logon?"""
    global _autostart, _autostart_at
    if not refresh and _autostart is not None \
            and time.monotonic() - _autostart_at < 30:
        return _autostart
    _autostart = _quiet(f'schtasks /Query /TN "{TASK_NAME}"')
    _autostart_at = time.monotonic()
    return _autostart


def autostart_set(enable):
    """Turn start-at-logon on or off.

    Only the scheduled task is used - it starts the app at logon (with no
    delay, see _create_task) and restarts it after a crash. There is
    deliberately NO fallback into the Startup folder: when the task cannot be
    created the user has to be told, not quietly given a different mechanism
    they did not ask for.
    """
    global _autostart
    if CRASH:
        # The logon task belongs to the installed app, whatever copy asks.
        log("Test run: Task Scheduler left alone.")
        return False
    if enable:
        if _create_task():
            log("Start at logon enabled (scheduled task).")
        else:
            log("Start at logon could NOT be enabled.")
            if not NO_DIALOG:
                user32.MessageBoxW(0, tx("err_autostart"), APP_NAME, 0x30)
    else:
        _quiet(f'schtasks /Delete /F /TN "{TASK_NAME}"')
        # Asked, not assumed. The task carries the highest privileges, so a
        # copy started without them may not be allowed to delete it - and the
        # log used to say "disabled" regardless, while the switch flipped back
        # on with no word why.
        if autostart_enabled(refresh=True):
            log("Start at logon could NOT be disabled.")
            if not NO_DIALOG:
                user32.MessageBoxW(0, tx("err_autostart_off"), APP_NAME, 0x30)
        else:
            log("Start at logon disabled.")
    _autostart = None
    return autostart_enabled(refresh=True)


# ---------------------------------------------------------------- Windows

_mutex = None
ERROR_ALREADY_EXISTS = 183


def dark_titlebar(window):
    """Ask Windows to draw the title bar dark, like the rest of the window.

    Without it a white bar sits on top of a dark window and the whole thing
    looks unfinished. Attribute 20 is DWMWA_USE_IMMERSIVE_DARK_MODE on Windows
    10 2004 and newer, 19 on the builds before it - both are tried, and a
    failure is harmless (the bar just stays light).
    """
    try:
        window.update_idletasks()
        hwnd = int(window.frame(), 16)
        value = ctypes.c_int(1)
        for attribute in (20, 19):
            ctypes.windll.dwmapi.DwmSetWindowAttribute(
                wintypes.HWND(hwnd), ctypes.c_int(attribute),
                ctypes.byref(value), ctypes.sizeof(value))
    except Exception as error:
        log(f"Could not set the dark title bar: {error}")


def already_running():
    """True when another instance is already running.

    A named mutex - the operating system holds it for the lifetime of the
    process, so no stale lock file is left behind after a crash. The name has
    no 'Global\\' prefix, so it applies within the logged-in user.
    """
    global _mutex
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateMutexW.restype = wintypes.HANDLE
    k32.CreateMutexW.argtypes = [wintypes.LPCVOID, wintypes.BOOL,
                                 wintypes.LPCWSTR]
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = k32.CreateMutexW(None, False, startup.MUTEX_NAME)
    if ctypes.get_last_error() in (ERROR_ALREADY_EXISTS,
                                   startup.ERROR_ACCESS_DENIED):
        if handle:
            # Not kept: the lock exists while anybody holds a handle to it, so
            # this one would go on reporting a copy that has long ended.
            k32.CloseHandle(handle)
        return True
    _mutex = handle
    return False


def wait_for_a_quitting_copy():
    """Another copy is running. True when it was just quitting and is gone now.

    Quitting lets a pulse finish, so the old copy can live for seconds after
    its icon has disappeared. Starting the app again in that moment used to be
    answered by "already running" - about an app the user had just closed.
    """
    marker = startup.quit_marker(DATA)
    if not marker.exists():
        return False
    log("The previous copy is still quitting - waiting for it to end.")
    until = time.monotonic() + Engine.QUIT_WAIT_S + 5
    # Without the marker the wait is over as well: somebody else was faster.
    while time.monotonic() < until and marker.exists():
        time.sleep(0.25)
        if not already_running():
            return True
    return False


def just_signed_in():
    """Is a scheduled start the one at logon, not one after the app has died?"""
    at = startup.signed_in_at()
    if at is None:
        return False
    return 0 <= time.time() * 1e7 + 116444736000000000 - at < 180 * 1e7


def quit_by_user(line):
    """The user closes the app, from the window or from the icon."""
    log(line)
    try:
        if not startup.remember_the_quit(DATA):
            log("Task Scheduler may start the app again: Windows would not say "
                "when the user signed in, so the quit cannot be tied to it.")
    except OSError as error:
        log("Task Scheduler may start the app again, the note that it was "
            f"quit could not be written: {error}")


_data_mutexes = {}       # mutex name -> handle, held for the process's life


def data_folder_in_use(folder=None):
    """True when another copy already uses this data folder, False when this
    process holds it now, None when Windows would not say.

    A second lock beside the single-instance one: test mode (--crash) skips
    that one to run next to the installed app, and must then still never
    share its log and crash trace. Named after the folder, so a copy with a
    data folder of its own is free to run. A different name from the
    single-instance mutex on purpose - the installer looks for that one.
    """
    folder = Path(folder or DATA)
    key = os.path.normcase(os.path.abspath(str(folder)))
    name = ("DaKeepSpeakersAlive_data_"
            + hashlib.sha256(key.encode("utf-8")).hexdigest()[:32])
    k32 = ctypes.windll.kernel32
    k32.CreateMutexW.restype = wintypes.HANDLE
    k32.CreateMutexW.argtypes = [wintypes.LPCVOID, wintypes.BOOL,
                                 wintypes.LPCWSTR]
    handle = k32.CreateMutexW(None, False, name)
    already = k32.GetLastError() == ERROR_ALREADY_EXISTS
    if not handle:
        return None
    if already or name in _data_mutexes:
        k32.CloseHandle(wintypes.HANDLE(handle))
        return True
    _data_mutexes[name] = handle
    return False


def release_data_folders():
    """Let go of every data folder held - for the tests only."""
    for handle in _data_mutexes.values():
        ctypes.windll.kernel32.CloseHandle(wintypes.HANDLE(handle))
    _data_mutexes.clear()


# ------------------------------------------- the end of the Windows session

WM_QUERYENDSESSION = 0x0011
WM_ENDSESSION = 0x0016
ENDSESSION_CLOSEAPP = 0x1
ENDSESSION_LOGOFF = 0x80000000
SESSION_WINDOW = "DaKeepSpeakersAliveSessionEnd"

_WNDPROC = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, wintypes.HWND, wintypes.UINT,
                              wintypes.WPARAM, wintypes.LPARAM)


class _WNDCLASSW(ctypes.Structure):
    _fields_ = [("style", wintypes.UINT), ("lpfnWndProc", _WNDPROC),
                ("cbClsExtra", ctypes.c_int), ("cbWndExtra", ctypes.c_int),
                ("hInstance", wintypes.HINSTANCE), ("hIcon", wintypes.HANDLE),
                ("hCursor", wintypes.HANDLE), ("hbrBackground", wintypes.HANDLE),
                ("lpszMenuName", wintypes.LPCWSTR),
                ("lpszClassName", wintypes.LPCWSTR)]


def session_end_line(flags):
    """What the log says for the flags Windows sends with WM_ENDSESSION."""
    if flags & ENDSESSION_LOGOFF:
        return "Ended: the user is signing out of Windows."
    return "Ended: Windows is shutting down or restarting."


def watch_session_end():
    """Write the end of the run when Windows takes the app down with it.

    Signing out and shutting down end the process without main() ever getting
    to its last line, so the log could not tell them from a crash. Windows
    announces both to every top-level window; this is a hidden one of our own,
    in a thread of its own, so a busy Tk loop cannot make it miss the message.

    Its own handle to user32: the prototypes set here must not land on the
    functions pystray uses.
    """
    u32 = ctypes.WinDLL("user32", use_last_error=True)
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.GetModuleHandleW.restype = wintypes.HMODULE
    k32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
    u32.DefWindowProcW.restype = ctypes.c_ssize_t
    u32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT,
                                   wintypes.WPARAM, wintypes.LPARAM]
    u32.RegisterClassW.argtypes = [ctypes.POINTER(_WNDCLASSW)]
    u32.CreateWindowExW.restype = wintypes.HWND
    u32.CreateWindowExW.argtypes = [
        wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
        ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.HWND,
        wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID]
    u32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND,
                                wintypes.UINT, wintypes.UINT]
    u32.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]

    def on_message(hwnd, message, wparam, lparam):
        if message == WM_QUERYENDSESSION:
            return 1                # never in the way of a shutdown
        if message == WM_ENDSESSION:
            flags = lparam & 0xFFFFFFFF
            if not wparam:
                pass                # called off, the session goes on
            elif flags & ENDSESSION_CLOSEAPP and not flags & ENDSESSION_LOGOFF:
                # Only a request, and the app may well outlive it - so not the
                # end of the run, just the reason if one follows.
                log("An installer asked Windows to close the app.")
            else:
                # The end first: Windows may be gone before a pulse is. The
                # engine starts no other, and one still going out is part of
                # this line, because its own may not follow it any more.
                cut_short = ENGINE.playing() is not None
                say_ended(session_end_line(flags)
                          + (" A pulse was going out." if cut_short else ""))
                ENGINE.hold_still()
            return 0
        return u32.DefWindowProcW(hwnd, message, wparam, lparam)

    procedure = _WNDPROC(on_message)    # kept alive by the loop below
    instance = k32.GetModuleHandleW(None)
    window_class = _WNDCLASSW(lpfnWndProc=procedure, hInstance=instance,
                              lpszClassName=SESSION_WINDOW)
    if not u32.RegisterClassW(ctypes.byref(window_class)) or not \
            u32.CreateWindowExW(0, SESSION_WINDOW, SESSION_WINDOW, 0, 0, 0, 0,
                                0, None, None, instance, None):
        log("The end of the Windows session will not be logged: error "
            f"{ctypes.get_last_error()}")
        return
    message = wintypes.MSG()
    while u32.GetMessageW(ctypes.byref(message), None, 0, 0) > 0:
        u32.DispatchMessageW(ctypes.byref(message))


# ---------------------------------------------------------------- labels

def minutes_label(minutes, key_one, key_few, key_many):
    """Czech needs three forms (1 minuta / 3 minuty / 5 minut), English one.

    The choice lives here and not in texts.py, because a translation table
    cannot decide grammar.
    """
    if texts.language() != "cs":
        # English still has singular and plural - "1 minutes" is a bug users
        # notice immediately
        return tx(key_one if minutes == 1 else key_many, m=minutes, h=minutes)
    if minutes == 1:
        return tx(key_one, m=minutes, h=minutes)
    if 2 <= minutes <= 4:
        return tx(key_few, m=minutes, h=minutes)
    return tx(key_many, m=minutes, h=minutes)


def interval_label(seconds):
    if seconds < 60:
        return tx("opt_seconds", s=seconds)
    return minutes_label(seconds // 60, "opt_minute", "opt_minutes",
                         "opt_minutes_5")


def pause_label(minutes):
    if minutes < 60:
        return tx("opt_pause_min", m=minutes)
    return minutes_label(minutes // 60, "opt_pause_hour", "opt_pause_hours",
                         "opt_pause_hours_5")


def number(value):
    """0.4 -> "0,4" in Czech; whole numbers without the decimal point."""
    text = f"{value:g}"
    return text.replace(".", ",") if texts.language() == "cs" else text


def seconds_text(value):
    """Like number(), but always with one decimal place.

    A running count must not jump between "1" and "1,2" as it passes a whole
    second - the width of the text would change under the user's eyes.
    """
    text = f"{value:.1f}"
    return text.replace(".", ",") if texts.language() == "cs" else text


# ---------------------------------------------------------------- window

# The colours of the states, in one place: the status card and the pulse bar
# both show the same thing and must not drift apart.
#
# "partial" is amber rather than red on purpose - some speakers did get the
# pulse, so the app is doing its job for them; red would send the user hunting
# for a fault that is not there.
STATE_COLOUR = {"ok": "#7fd39b", "off": "#c3ccd8", "paused": "#f0c479",
                "partial": "#ffb066", "error": "#ff9f9f"}


class Scroller(tk.Canvas):
    """A vertical scrollbar drawn by hand.

    The Tk scrollbar on Windows ignores colour settings (the system draws it),
    so a light grey bar would stay in the dark window where it does not belong.
    """
    WIDTH = 11
    MIN_THUMB = 34              # so that a small thumb can still be grabbed

    def __init__(self, parent, view):
        super().__init__(parent, width=self.WIDTH, bg="#151920",
                         highlightthickness=0, cursor="hand2")
        self.view = view                # yview of the area being scrolled
        self.first, self.last = 0.0, 1.0
        self.grab = None                # cursor offset from the top edge
        self.hovered = False
        # e=None for the same reason the option rows do it: while the window
        # is being torn down an event can still reach a widget on its way out,
        # and Tk then calls the handler with nothing to hand it. Without the
        # default that is a TypeError printed to a console the packaged build
        # does not have.
        self.bind("<Configure>", lambda e=None: self._draw())
        self.bind("<Button-1>", self._press)
        self.bind("<B1-Motion>", self._drag)
        self.bind("<ButtonRelease-1>",
                  lambda e=None: setattr(self, "grab", None))
        self.bind("<Enter>", lambda e=None: self._hover(True))
        self.bind("<Leave>", lambda e=None: self._hover(False))

    def set_view(self, first, last):
        self.first, self.last = float(first), float(last)
        self._draw()

    def _hover(self, hovering):
        self.hovered = hovering
        self._draw()

    def _thumb(self):
        """Returns (from, to) in pixels."""
        v = self.winfo_height()
        start, end = self.first * v, self.last * v
        if end - start < self.MIN_THUMB:    # a short thumb cannot be hit
            mid = (start + end) / 2
            start = max(0, min(v - self.MIN_THUMB, mid - self.MIN_THUMB / 2))
            end = start + self.MIN_THUMB
        return start, end

    def _draw(self):
        self.delete("all")
        start, end = self._thumb()
        s = self.WIDTH
        self.create_rectangle(2, start + 1, s - 2, end - 1, width=0,
                              fill="#4d5866" if self.hovered else "#3a4350")

    def _press(self, event):
        start, end = self._thumb()
        if start <= event.y <= end:
            self.grab = event.y - start
        else:                            # click beside the thumb = page jump
            self.view("scroll", 1 if event.y > end else -1, "pages")

    def _drag(self, event):
        if self.grab is None:
            return
        v = max(1, self.winfo_height())
        self.view("moveto", max(0.0, min(1.0, (event.y - self.grab) / v)))


class PulseBar(tk.Frame):
    """A bar that fills over the length of the pulse, with the time under it.

    Why it exists: the pulse is inaudible on purpose, so pressing "Try a pulse"
    would otherwise do nothing a user can see, and a working app would look
    exactly like a broken one.

    It draws what the window's animation loop hands it and decides nothing on
    its own; the last values are kept only so the bar can repaint itself when
    the window is resized.
    """

    HEIGHT = 10

    def __init__(self, parent, caption_colour):
        super().__init__(parent, bg=parent["bg"])
        self.track = "#232b36"          # same shade as a button
        self.canvas = tk.Canvas(self, height=self.HEIGHT, bg=parent["bg"],
                                highlightthickness=0)
        self.canvas.pack(fill="x")
        self.caption = tk.Label(self, text="", bg=parent["bg"],
                                fg=caption_colour, font=("Segoe UI", 9),
                                height=1, anchor="w", justify="left")
        # A fixed height of one line: the caption comes and goes, and the card
        # must not change size under the user's hand while it does.
        self.caption.pack(fill="x", pady=(3, 0))
        self.shown = (0.0, "", STATE_COLOUR["ok"])
        self.canvas.bind("<Configure>", lambda e=None: self._draw())

    def show(self, done, span, error=None, partly=False):
        """`done` and `span` in seconds; span of 0 means nothing is playing.

        `partly` marks a pulse that reached some devices and not others - the
        bar has to say the same thing as the status card, or the window
        contradicts itself in two places at once.
        """
        fraction = 0.0 if span <= 0 else min(1.0, max(0.0, done / span))
        state = ("partial" if partly else "error") if error else "ok"
        colour = STATE_COLOUR[state]
        if error:
            # Before span, on purpose. A pulse that had nowhere to play takes
            # zero seconds, and reading span first made the bar answer an
            # outright failure with a blank line.
            caption = tx("bar_partial" if partly else "bar_failed")
        elif span <= 0:
            caption = ""
        elif fraction >= 1.0:
            caption = tx("bar_done", total=seconds_text(span))
        else:
            caption = tx("bar_playing", done=seconds_text(done),
                         total=seconds_text(span))
        if (fraction, caption, colour) == self.shown:
            return                      # nothing changed, nothing to repaint
        self.shown = (fraction, caption, colour)
        self.caption.configure(text=caption)
        self._draw()

    def _draw(self):
        fraction, _, colour = self.shown
        width = self.canvas.winfo_width()
        self.canvas.delete("all")
        self._pill(0, width, self.track)
        filled = width * fraction
        if filled >= 1:
            self._pill(0, filled, colour)

    def _pill(self, start, end, colour):
        """A rectangle with round ends - Tk cannot draw one in a single call."""
        c, h = self.canvas, self.HEIGHT
        r = min(h / 2, (end - start) / 2)
        if r <= 0:
            return
        c.create_oval(start, 0, start + 2 * r, h, fill=colour, width=0)
        c.create_oval(end - 2 * r, 0, end, h, fill=colour, width=0)
        if end - start > 2 * r:
            c.create_rectangle(start + r, 0, end - r, h, fill=colour, width=0)


class Settings:
    """The settings window. The app has no main window - this one is created
    on demand from the tray icon and destroyed when it is closed."""

    CARD_WIDTH = 620        # width of one column; wider reads badly
    BG = "#1b1f26"          # window background
    CARD = "#151920"        # card background
    FG = "#e6ebf2"          # normal text
    DIM = "#a9b4c2"         # secondary text - deliberately not darker grey
    LABEL = "#9aa4b2"       # label above a drop-down

    INTERVALS = [30, 60, 120, 180, 300, 600, 900]
    # The lists reach far enough that a nonsensical combination is REACHABLE
    # (5 Hz in a 0.1 s pulse is a fifth of a wave) - otherwise the warning
    # below the controls could never appear and would be guarding nothing.
    FREQS = [5, 10, 15, 20, 25, 30, 40, 50, 60, 80, 100]
    AMPS = [0.1, 0.2, 0.5, 1.0, 2.0, 3.0, 5.0, 10.0]
    DURATIONS = [0.1, 0.2, 0.3, 0.4, 0.6, 1.0, 2.0]
    PAUSES = [15, 30, 60, 120, 240, 480]

    def __init__(self, root, tray=None):
        self.root = root
        self.tray = tray
        self.win = None
        self.ticker = None
        self.anim = None
        self.rescan = None          # a re-read waiting for the pulse to end
        self.bars = []
        self.bar_full_until = 0.0
        self.bar_wait_until = 0.0
        self.bar_count_before = 0

    # --- open / close ---------------------------------------------------

    def toggle(self):
        if self.win is not None and self.win.winfo_exists():
            self.close()
        else:
            self.open()

    def open(self):
        if self.win is not None and self.win.winfo_exists():
            self.win.deiconify()
            self.win.lift()
            self.win.focus_force()
            return
        self._create()

    def close(self):
        if self.win is None:
            return
        self._remember_window()
        for handle in (self.ticker, self.anim):
            if handle is None:
                continue
            try:
                self.win.after_cancel(handle)
            except tk.TclError:
                pass        # window already gone - the callback went with it
        # Not self.rescan: the user asked for the list to be read again, and
        # closing the window or switching its language takes nothing back.
        self.ticker = self.anim = None
        self.win.destroy()
        self.win = None

    def _remember_window(self):
        """Size and position are read from the window itself, never kept in a
        second variable that could go stale."""
        try:
            geometry = self.win.geometry()
            if geometry != CFG.get("window_geometry"):
                CFG["window_geometry"] = geometry
                save_cfg(CFG)
        except tk.TclError:
            pass        # window already gone - nothing worth remembering

    def _create(self):
        w = tk.Toplevel(self.root)
        self.win = w
        w.title(tx("window_title", app=APP_NAME))
        w.configure(bg=self.BG)
        w.geometry(CFG.get("window_geometry") or "700x760")
        if ICON_PATH:
            try:
                w.iconbitmap(default=str(ICON_PATH))
            except tk.TclError:
                pass        # a damaged icon must not stop the window
        dark_titlebar(w)
        # The app has no main window, so Windows will not hand it focus on its
        # own - it has to ask.
        w.deiconify()
        w.lift()
        w.attributes("-topmost", True)
        w.after(300, lambda: w.attributes("-topmost", False))
        w.focus_force()
        w.protocol("WM_DELETE_WINDOW", self.close)

        # The language switch sits OUTSIDE the scrolled area, so it stays in
        # the corner instead of sliding away with the content. Packed before
        # the canvas and the scrollbar, which then share what is left.
        header = tk.Frame(w, bg=self.BG)
        header.pack(side="top", fill="x")
        marks.LanguageFlags(header, self._change_language, self.FG).pack(
            side="right", padx=(0, 20), pady=(10, 0))

        # The content lives in a scrollable area: on a short screen the window
        # would otherwise cut off the bottom with no way to reach it.
        self.canvas = tk.Canvas(w, bg=self.BG, highlightthickness=0)
        self.scroller = Scroller(w, self.canvas.yview)
        self.scroller_shown = False
        self.canvas.configure(yscrollcommand=self._scroller_state)
        self.canvas.pack(side="left", fill="both", expand=True)

        inner = tk.Frame(self.canvas, bg=self.BG)
        self.inner_window = self.canvas.create_window((0, 0), window=inner,
                                                      anchor="nw")
        self.grid_frame = tk.Frame(inner, bg=self.BG)
        self.grid_frame.pack(anchor="n", pady=(14, 10))
        # One frame per column, each packing its own cards under one another.
        # _relayout only moves these two - never the cards themselves, which
        # Tk would not allow anyway.
        self.column_frames = [tk.Frame(self.grid_frame, bg=self.BG)
                              for _ in range(2)]

        def measured(_=None):
            content = self.canvas.bbox("all")
            if not content:
                return
            # The scrolled region must be at least as tall as the area itself.
            # When it is smaller, Tk CENTRES it while scrolling - the content
            # then jumps to the middle of the window on a wheel turn.
            height = max(content[3], self.canvas.winfo_height())
            self.canvas.configure(scrollregion=(0, 0, content[2], height))
            self.canvas.itemconfigure(self.inner_window,
                                      width=self.canvas.winfo_width())

        inner.bind("<Configure>", measured)
        self.canvas.bind("<Configure>",
                         lambda e=None: (measured(), self._relayout()))
        # Bound to the WINDOW, not with bind_all: a bind_all binding outlives
        # the window it was made for, so opening the settings a second time
        # would scroll two lines per notch, a third time three.
        w.bind("<MouseWheel>", self._wheel)

        self.cards = []
        self.bars = []
        self.anim = None
        self.bar_full_until = 0.0   # a finished bar stays visible this long
        self.bar_wait_until = 0.0   # a pulse was asked for and has yet to start
        self.bar_count_before = ENGINE.count    # pulses sent before this one
        self.columns = 0
        self._build()
        self._relayout()
        self._set_minimum()
        self._tick()

    # --- layout helpers --------------------------------------------------

    def _card(self, title, description, column):
        """One settings section - heading, short explanation, content.

        `column` (0 or 1) says which side the card belongs on in a wide
        window. It is given here, at the card, rather than worked out from a
        count: Tk cannot move a widget to another parent afterwards, so the
        card is packed into its column at birth and stays there. What
        _relayout changes is where the two COLUMNS sit, not where the cards
        sit - so the height of a card on one side can never leave a gap on
        the other.

        In a narrow window the columns stack, so the cards come out in the
        order column 0 first, then column 1 - keep that in mind when adding
        one.
        """
        outer = tk.Frame(self.column_frames[column], bg=self.BG)
        outer.pack(side="top", fill="x", pady=(0, 14))
        self.cards.append(outer)
        tk.Label(outer, text=title, bg=self.BG, fg=self.FG,
                 font=("Segoe UI", 12, "bold")).pack(anchor="w", pady=(0, 1))
        if description:
            tk.Label(outer, text=description, bg=self.BG, fg=self.DIM,
                     justify="left", wraplength=self.CARD_WIDTH - 20,
                     font=("Segoe UI", 9)).pack(anchor="w", pady=(0, 5))
        inner = tk.Frame(outer, bg=self.CARD, padx=16, pady=12)
        inner.pack(fill="both", expand=True)
        return inner

    def _relayout(self, event=None):
        """One or two columns, depending on how wide the window is.

        Only the two column FRAMES are placed here; the cards inside them are
        packed under one another and never move. That is what keeps the
        layout tight. Placing the cards in a grid directly - which is what
        this did at first - looked broken, because a grid row is as tall as
        the TALLER of the two cards in it: a short card left a couple of
        hundred pixels of empty space under itself while the tall one beside
        it filled the row.
        """
        width = self.canvas.winfo_width()
        wanted = 2 if width >= 2 * self.CARD_WIDTH + 100 else 1
        if wanted == self.columns:
            return
        self.columns = wanted

        # All columns equally wide and fixed - otherwise every card sets its
        # width by its own content and the blocks come out uneven.
        for i in range(2):
            self.grid_frame.grid_columnconfigure(
                i, minsize=(self.CARD_WIDTH + 10) if i < wanted else 0,
                weight=1 if i < wanted else 0,
                uniform="cards" if i < wanted else "")

        for index, column in enumerate(self.column_frames):
            # the padding has to be the same on BOTH columns, otherwise one
            # column ends up narrower by that gap
            gap = 10 if wanted == 2 else 0
            if wanted == 2:
                column.grid(row=0, column=index, sticky="new",
                            padx=(0, gap) if index == 0 else (gap, 0))
            else:
                # stacked, so the cards keep the order they were built in
                column.grid(row=index, column=0, sticky="new", padx=0)
        self.links_frame.grid(row=1 if wanted == 2 else len(self.column_frames),
                              column=0, columnspan=wanted, sticky="ew",
                              pady=(2, 22))
        self._set_minimum()

    def _set_minimum(self):
        """The CONTENT decides the smallest window size, not a guess.

        Width comes from one column; the height is capped by the screen,
        because the content scrolls anyway.
        """
        if self.win is None or not self.win.winfo_exists():
            return
        self.win.update_idletasks()
        width = min(self.CARD_WIDTH + 70, self.win.winfo_screenwidth() - 80)
        height = min(520, self.win.winfo_screenheight() - 160)
        self.win.minsize(width, height)

    def _scroller_state(self, first, last):
        """Show the scrollbar only when the content does not fit.

        We keep our own record of whether it is shown - winfo_ismapped() only
        tells the truth after a redraw, so with two changes in quick
        succession it answers according to the old state.
        """
        self.scroller.set_view(first, last)
        fits = float(first) <= 0.0 and float(last) >= 1.0
        if fits and self.scroller_shown:
            self.scroller.pack_forget()
            self.scroller_shown = False
        elif not fits and not self.scroller_shown:
            self.scroller.pack(side="right", fill="y")
            self.scroller_shown = True

    def _wheel(self, event):
        if self.win is None or not self.win.winfo_exists():
            return
        if not self.scroller_shown:
            return
        self.canvas.yview_scroll(-1 if event.delta > 0 else 1, "units")

    # --- controls --------------------------------------------------------

    def _link(self, parent, text, action):
        """Clickable text - not a button. Underlined only on hover."""
        t = tk.Label(parent, text=text, bg=parent["bg"], fg="#7cc0ff",
                     font=("Segoe UI", 10), cursor="hand2")
        t.bind("<Button-1>", lambda e=None: action())
        t.bind("<Enter>", lambda e=None: t.configure(
            font=("Segoe UI", 10, "underline")))
        t.bind("<Leave>", lambda e=None: t.configure(font=("Segoe UI", 10)))
        return t

    def _button(self, parent, text, action):
        t = tk.Label(parent, text=f"  {text}  ", bg="#232b36", fg=self.FG,
                     padx=12, pady=7, font=("Segoe UI", 10), cursor="hand2")
        t.bind("<Button-1>", lambda e=None: action())
        t.bind("<Enter>", lambda e=None: t.configure(bg="#2f3743"))
        t.bind("<Leave>", lambda e=None: t.configure(bg="#232b36"))
        return t

    def _pulse_bar(self, parent):
        """The progress bar under a button that sends a pulse.

        Both such buttons get one, and both are fed from the engine by the same
        animation loop - so they cannot end up showing different things.
        """
        bar = PulseBar(parent, self.LABEL)
        bar.pack(fill="x", pady=(10, 0))
        self.bars.append(bar)
        return bar

    # The drawing lives in marks.py so that everything that draws a checkbox
    # draws the same one.
    def _option(self, parent, text, on, action, round_mark=False):
        """A row with a mark and a label - the whole row is clickable."""
        row = tk.Frame(parent, bg=parent["bg"], cursor="hand2")
        row.pack(anchor="w", pady=2, fill="x")
        c = tk.Canvas(row, width=marks.SIZE, height=marks.SIZE,
                      bg=parent["bg"], highlightthickness=0, cursor="hand2")
        c.pack(side="left", padx=(0, 9))
        p = tk.Label(row, text=text, bg=parent["bg"], fg="#d7dde5",
                     font=("Segoe UI", 10), cursor="hand2", justify="left",
                     wraplength=self.CARD_WIDTH - 70)
        p.pack(side="left")
        row.on, row.hovered = on, False

        def redraw():
            marks.draw(c, row.on, round_mark, row.hovered)

        def hover(hovering):
            row.hovered = hovering
            redraw()

        # the handlers tolerate being called without an event (e=None): while
        # a row is being destroyed an event can still reach a widget that is
        # going away
        for widget in (row, c, p):
            widget.bind("<Button-1>", lambda e=None: action())
            widget.bind("<Enter>", lambda e=None: hover(True))
            widget.bind("<Leave>", lambda e=None: hover(False))
        row.redraw = redraw
        redraw()
        return row

    def _switch(self, parent, text, key, read=None, write=None):
        """A checkbox bound either to a settings key, or to a pair of
        functions (start at logon, which lives in Task Scheduler)."""
        state = {"on": read() if read else bool(CFG.get(key, False))}

        def changed():
            state["on"] = not state["on"]
            if write:
                state["on"] = bool(write(state["on"]))
            else:
                CFG[key] = state["on"]
                save_cfg(CFG)
                log(f"Setting '{key}' = {CFG[key]}")
                ENGINE.wake.set()
            row.on = state["on"]
            row.redraw()
            self._refresh_status()
            if self.tray:
                self.tray.refresh()

        row = self._option(parent, text, state["on"], changed)
        row.key = key
        return row

    def _select(self, parent, label, pairs, current, action):
        """A drop-down list. Every setting in the window is one of these, so
        the controls all look and behave the same."""
        if label:
            tk.Label(parent, text=label, bg=parent["bg"], fg=self.LABEL,
                     font=("Segoe UI", 9)).pack(anchor="w", pady=(6, 0))
        labels = [text for text, _ in pairs]
        selected = next((text for text, value in pairs if value == current),
                        labels[0])
        var = tk.StringVar(value=selected)

        def changed(*_):
            for text, value in pairs:
                if text == var.get():
                    action(value)
                    break

        m = tk.OptionMenu(parent, var, *labels, command=changed)
        # indicatoron=0 hides the default Tk rectangle, which refuses to be
        # styled; an arrow is placed on the right instead
        m.configure(bg="#232b36", fg=self.FG, activebackground="#2f3743",
                    activeforeground="#fff", highlightthickness=0,
                    borderwidth=0, font=("Segoe UI", 10), anchor="w",
                    pady=6, padx=10, indicatoron=0)
        m["menu"].configure(bg="#232b36", fg=self.FG, borderwidth=0,
                            activebackground="#2f3743", activeforeground="#fff",
                            font=("Segoe UI", 10))
        m.pack(anchor="w", fill="x", pady=(1, 4))
        arrow = tk.Label(m, text="▾", bg="#232b36", fg="#c3ccd8",
                         font=("Segoe UI", 14))
        arrow.place(relx=1.0, rely=0.5, anchor="e", x=-12)
        # clicking the arrow opens the menu directly - more reliable than
        # sending a synthetic event to the menubutton
        arrow.bind("<Button-1>", lambda e=None: m["menu"].post(
            m.winfo_rootx(), m.winfo_rooty() + m.winfo_height()))
        return var

    # --- the cards -------------------------------------------------------

    def _build(self):
        # --- 1. status -------------------------------------------------
        card = self._card(tx("card_status"), None, 0)
        self.status_line = tk.Label(card, text="", bg=self.CARD, fg=self.FG,
                                    font=("Segoe UI", 11, "bold"),
                                    justify="left",
                                    wraplength=self.CARD_WIDTH - 40)
        self.status_line.pack(anchor="w")
        # The reason sits right under the headline, in the headline's colour
        # and not in the dim grey of the rest: buried among "last pulse",
        # "next pulse" and "pulses sent" it went unread, which is the whole
        # point of a message that explains the red line above it.
        # Packed and unpacked as it comes and goes, so there is no empty gap
        # in the card while nothing is wrong.
        self.status_problem = tk.Label(card, text="", bg=self.CARD,
                                       fg=STATE_COLOUR["error"],
                                       font=("Segoe UI", 9), justify="left",
                                       wraplength=self.CARD_WIDTH - 40)
        self.status_detail = tk.Label(card, text="", bg=self.CARD, fg=self.DIM,
                                      font=("Segoe UI", 9), justify="left",
                                      wraplength=self.CARD_WIDTH - 40)
        self.status_detail.pack(anchor="w", pady=(4, 8))
        self._button(card, tx("btn_pulse_now"),
                     self._pulse_now).pack(anchor="w")
        self._pulse_bar(card)

        # --- 2. devices ------------------------------------------------
        card = self._card(tx("card_devices"), tx("card_devices_desc"), 0)
        self._switch(card, tx("sw_use_default"), "use_default_device")
        self.devices_frame = tk.Frame(card, bg=self.CARD)
        self.devices_frame.pack(fill="x", pady=(2, 0))
        self._link(card, tx("link_rescan"),
                   self._rescan).pack(anchor="w", pady=(8, 0))
        self._fill_devices()

        # --- 3. interval -----------------------------------------------
        card = self._card(tx("card_interval"), tx("card_interval_desc"), 0)
        self._select(card, tx("lbl_interval"),
                     [(interval_label(s), s) for s in self.INTERVALS],
                     int(CFG.get("interval_s", 180)),
                     lambda v: self._set("interval_s", v))
        # The spacing comes from the engine, never written into the text: the
        # label would otherwise go on promising the old figure after the
        # constant changed.
        self._switch(card, tx("sw_wake_repeat", s=Engine.FOLLOW_UP_S),
                     "repeat_after_wake")
        # Indented to line up with the label beside the mark, so it reads as
        # this switch's explanation and not as a new paragraph in the card -
        # the same as the correction switch in the signal card.
        tk.Label(card, text=tx("sw_wake_repeat_desc"), bg=self.CARD,
                 fg=self.DIM, font=("Segoe UI", 9), justify="left",
                 wraplength=self.CARD_WIDTH - 70).pack(
                     anchor="w", padx=(marks.SIZE + 9, 0), pady=(0, 2))

        # --- 4. signal -------------------------------------------------
        # Frequency, then length, then volume - and the volume last because the
        # correction switch belongs directly under it. A checkbox under a
        # drop-down it has nothing to do with reads as if it belonged to that
        # one instead.
        card = self._card(tx("card_signal"), tx("card_signal_desc"), 1)
        self._select(card, tx("lbl_freq"),
                     [(tx("opt_hz", v=number(v)), v) for v in self.FREQS],
                     CFG.get("freq_hz", 20),
                     lambda v: self._set("freq_hz", v, warn=True))
        self._select(card, tx("lbl_duration"),
                     [(tx("opt_sec", v=number(v)), v) for v in self.DURATIONS],
                     CFG.get("duration_s", 0.4),
                     lambda v: self._set("duration_s", v, warn=True))
        self._select(card, tx("lbl_amp"),
                     [(tx("opt_percent", v=number(v)), v) for v in self.AMPS],
                     CFG.get("amp_percent", 1.0),
                     lambda v: self._set("amp_percent", v))
        self._switch(card, tx("sw_amp_correction"), "amp_correction")
        # Indented to line up with the label beside the mark, so it reads as
        # this switch's explanation and not as a new paragraph in the card.
        tk.Label(card, text=tx("sw_amp_correction_desc"), bg=self.CARD,
                 fg=self.DIM, font=("Segoe UI", 9), justify="left",
                 wraplength=self.CARD_WIDTH - 70).pack(
                     anchor="w", padx=(marks.SIZE + 9, 0), pady=(0, 2))
        self.warn_label = tk.Label(card, text="", bg=self.CARD, fg="#ffcf8a",
                                   font=("Segoe UI", 9), justify="left",
                                   wraplength=self.CARD_WIDTH - 40)
        self.warn_label.pack(anchor="w", pady=(2, 6))
        self._button(card, tx("btn_test"), self._pulse_now).pack(anchor="w")
        self._pulse_bar(card)
        self._refresh_warning()

        # --- 5. application --------------------------------------------
        card = self._card(tx("card_app"), None, 1)
        self.sw_active = self._switch(card, tx("sw_active"), "active")
        self.sw_autostart = self._switch(card, tx("sw_autostart"), None,
                                         autostart_enabled, autostart_set)
        # No switch for the log any more, and no link here either - the link
        # lives with the other links at the foot of the window. Writing the
        # log costs 28 kB a day (measured over ten days of real use) and can
        # never pass 4 MB, because rotation keeps two files of two - so there
        # was nothing to protect anyone from. What switching it off did cost
        # was the one record of what the app did in the moments nobody can
        # reproduce: the "a partial pulse is logged as a total failure" bug
        # was found in a real log, not by any test here. The key stays in
        # config.json for anyone who really wants it off.
        # Where the problems from problem() surface. Amber like the pulse
        # warning above, because it is the same kind of message: nothing is
        # broken beyond repair, but the user has to know. Filled in by
        # _refresh_status; hidden while there is nothing to say, so a healthy
        # run leaves no gap in the card.
        self.problem_label = tk.Label(card, text="", bg=self.CARD,
                                      fg="#ffcf8a", font=("Segoe UI", 9),
                                      justify="left",
                                      wraplength=self.CARD_WIDTH - 40)
        # No language drop-down here: the flags in the top right corner are
        # the one place it is switched. Two controls for one setting is two
        # truths waiting to disagree.

        # --- 6. pause --------------------------------------------------
        card = self._card(tx("card_pause"), tx("card_pause_desc"), 1)
        self.pause_var = self._select(
            card, None,
            [(tx("opt_not_paused"), 0)]
            + [(pause_label(m), m) for m in self.PAUSES],
            0, self._pause)

        # --- links ------------------------------------------------------
        # Laid out like Da BT Dynamic Lock, which is the pattern this project
        # follows: the links belong together at the foot of the window rather
        # than scattered through the cards they happen to relate to.
        self.links_frame = tk.Frame(self.grid_frame, bg=self.BG)

        def separator(parent):
            tk.Label(parent, text="   ·   ", bg=self.BG, fg=self.DIM,
                     font=("Segoe UI", 10)).pack(side="left")

        row = tk.Frame(self.links_frame, bg=self.BG)
        row.pack(anchor="w")
        self._link(row, tx("link_manual"), self._open_manual).pack(side="left")
        separator(row)
        self._link(row, tx("link_log"), self._open_log).pack(side="left")
        separator(row)
        self._link(row, tx("link_project"),
                   self._open_project).pack(side="left")

        # The version belongs somewhere a user can find it when reporting a
        # problem. Same constant the file properties use, so the two can never
        # disagree.
        #
        # The update link sits right beside it because the two answer one
        # question: am I behind? The app deliberately does NOT ask the network
        # itself - the browser opens the release page and the user compares
        # the number here with the number there. A second row, so a narrow
        # window does not have to fit five items on one line.
        row = tk.Frame(self.links_frame, bg=self.BG)
        row.pack(anchor="w", pady=(3, 14))
        tk.Label(row, text=f"v{VERSION}", bg=self.BG, fg=self.DIM,
                 font=("Segoe UI", 10)).pack(side="left")
        separator(row)
        self._link(row, tx("link_updates"),
                   self._open_releases).pack(side="left")

        self._button(self.links_frame, tx("btn_quit"),
                     self._quit).pack(anchor="w")

    def _fill_devices(self):
        """The list of outputs. Rebuilt whenever it can have changed - the
        widgets are destroyed with it, so no row can survive with a stale
        device index."""
        for child in self.devices_frame.winfo_children():
            child.destroy()
        devices, default = outputs_for_window()
        chosen = list(CFG.get("devices", []))
        listed = set()

        for device in devices:
            name = device["name"]
            listed.add(_key(name))
            label = (tx("dev_default_mark", name=name)
                     if device["index"] == default else name)
            self._option(self.devices_frame, label,
                         find_output_chosen(name, chosen),
                         lambda n=name: self._toggle_device(n))

        # a device that is configured but not plugged in must stay visible,
        # otherwise it could not be unticked
        for name in chosen:
            if _key(name) not in listed:
                self._option(self.devices_frame,
                             tx("dev_missing", name=name), True,
                             lambda n=name: self._toggle_device(n))

        if not devices and not chosen:
            tk.Label(self.devices_frame, text=tx("dev_none_found"),
                     bg=self.CARD, fg=self.DIM,
                     font=("Segoe UI", 9)).pack(anchor="w")

    # --- actions ---------------------------------------------------------

    def _set(self, key, value, warn=False):
        CFG[key] = value
        save_cfg(CFG)
        log(f"Setting '{key}' = {value}")
        ENGINE.wake.set()
        if warn:
            self._refresh_warning()
        self._refresh_status()

    def _toggle_device(self, name):
        chosen = list(CFG.get("devices", []))
        wanted = _key(name)
        kept = [n for n in chosen if _key(n) != wanted]
        if len(kept) == len(chosen):
            kept.append(name)
        CFG["devices"] = kept
        save_cfg(CFG)
        log(f"Devices: {kept}")
        self._fill_devices()
        self._refresh_status()

    def _rescan(self):
        """Read the list again. While a pulse is going out it has to wait its
        turn, and it does so without blocking the window: it asks again. On
        the root, not on the window, which may be gone by then."""
        if self.rescan is not None:
            self.root.after_cancel(self.rescan)     # clicked twice
            self.rescan = None
        if not AUDIO_LOCK.acquire(timeout=0.1):
            self.rescan = self.root.after(500, self._rescan)
            return
        try:
            refresh_devices()
        finally:
            AUDIO_LOCK.release()
        if self.win is not None and self.win.winfo_exists():
            self._fill_devices()

    def _pulse_now(self):
        ENGINE.request_pulse()
        # The engine has to re-read the devices and open the output first, so
        # the bar is given a few seconds to wait for the sound to start -
        # otherwise a click on the button would look like nothing happened.
        self._start_bar(3.0)
        # the status refreshes on its own a moment later, once the pulse has
        # actually been played
        self._refresh_status()

    def _pause(self, minutes):
        ENGINE.pause(minutes)
        self._refresh_status()
        if self.tray:
            self.tray.refresh()

    def _change_language(self, code):
        if code == texts.language():
            return
        CFG["language"] = code
        save_cfg(CFG)
        texts.set_language(code)
        log(f"Language = {code}")
        # The whole window is rebuilt - every label is a finished string, so
        # there is nothing to re-translate in place.
        geometry = self.win.geometry()
        self.close()
        CFG["window_geometry"] = geometry
        self.open()
        if self.tray:
            self.tray.refresh()

    def _open(self, target, key="warn_open"):
        """Hand something to Windows to open, and SAY SO when it will not.

        Every link in the window goes through here, which is the point: a
        click that does nothing at all is the worst possible answer, and in a
        --windowed build it is the likely one - there is no console for the
        exception to land in, so the link would simply be dead in silence.

        The complaint is dropped again on the next success, because a link is
        a one-off action rather than a lasting condition: one failed click
        must not leave a warning standing for the rest of the session.

        Returns whether it worked, so a caller with a fallback can use it.
        """
        try:
            os.startfile(target)
        except OSError as error:
            log(f"Could not open {target}: {error}")
            problem(key, path=str(target), error=str(error))
            self._refresh_status()
            return False
        forget_problem(key)
        self._refresh_status()
        return True

    def _open_project(self):
        self._open(PROJECT_URL)

    def _open_releases(self):
        """The release page, so the user can compare their version with it.

        The app deliberately does not ask the network anything by itself: a
        program that keeps the speakers awake has no business making requests
        in the background, and a number on a page the user opens is honest
        about when it was checked.
        """
        self._open(f"{PROJECT_URL}/releases/latest")

    def _open_manual(self):
        """The manual in the window's language, wherever it happens to live.

        Found by pattern rather than by an exact name, so renaming a manual
        cannot silently break the link. In English the English one; when that
        is missing, Czech beats nothing at all.

        Installed, the manuals sit next to the program; run from source they
        are in docs\\ one level up.
        """
        patterns = (["*INFO-READ*.txt", "*INFO*.txt"] if texts.language() == "en"
                    else ["*INFO-CTI*.txt", "*INFO*.txt"])
        for pattern in patterns:
            for folder in (PROGRAM, HERE.parent / "docs", HERE):
                manual = next(folder.glob(pattern), None)
                if manual and self._open(manual):
                    return
        # Nothing found - or found and refused by Windows. A click that does
        # nothing at all is the worst answer, and the same manuals are in the
        # repository, so open that instead and write down why.
        log("No manual could be opened next to the program or in docs/ - "
            "opening the project page instead.")
        self._open(PROJECT_URL)

    def _open_log(self):
        """Open keep_alive.log in whatever Windows uses for text files.

        Its own message rather than the general one from _open(), because
        there is something useful to say here: WHERE the file lives. The file
        may genuinely not be there - writing the log can be switched off in
        config.json, and anyone can delete it - and then knowing the folder is
        the whole answer.
        """
        self._open(LOG_PATH, "warn_log_open")

    def _quit(self):
        quit_by_user("Quit by the user.")
        self.root.quit()

    # --- live status ------------------------------------------------------

    def _refresh_warning(self):
        p = periods(CFG.get("freq_hz", 20), CFG.get("duration_s", 0.4))
        if p >= 2:
            self.warn_label.configure(text="")
        else:
            self.warn_label.configure(text=tx(
                "warn_short_pulse", d=number(CFG.get("duration_s", 0.4)),
                f=number(CFG.get("freq_hz", 20)), p=number(round(p, 2))))

    def _refresh_status(self):
        if self.win is None or not self.win.winfo_exists():
            return
        state = ENGINE.state()
        if state == "paused":
            resumes = datetime.fromtimestamp(
                time.time() + ENGINE.paused()).strftime("%H:%M")
            headline = tx("st_paused", time=resumes)
        else:
            headline = tx({"ok": "st_running", "off": "st_off",
                           "partial": "st_partial",
                           "error": "st_error"}[state])
        self.status_line.configure(text=headline, fg=STATE_COLOUR[state])

        # Coloured by what the failure actually was, not by the current state:
        # switched off or paused, the app is grey, but the reason the last
        # pulse went wrong is still amber or red.
        problem = ENGINE.error_text() or ""
        if problem != self.status_problem.cget("text"):
            self.status_problem.configure(text=problem)
            if problem:
                self.status_problem.pack(anchor="w", pady=(4, 0),
                                         after=self.status_line)
            else:
                self.status_problem.pack_forget()
        if problem:
            self.status_problem.configure(
                fg=STATE_COLOUR["partial" if ENGINE.partly else "error"])

        # Problems with no other way of being seen (see problem()). Rendered
        # here, from the key and its arguments, so the window speaks the
        # user's language while the log stayed English.
        warnings = "\n".join(tx(key, **args)
                             for key, args in problems_to_show())
        if warnings != self.problem_label.cget("text"):
            self.problem_label.configure(text=warnings)
            if warnings:
                self.problem_label.pack(anchor="w", pady=(6, 0))
            else:
                self.problem_label.pack_forget()

        lines = []
        if ENGINE.last_wall is None:
            lines.append(tx("st_last_never"))
        else:
            lines.append(tx("st_last",
                            s=int(time.monotonic() - ENGINE.last_at),
                            time=ENGINE.last_wall.strftime("%H:%M:%S")))
        due = ENGINE.due_in()
        if due is None:
            lines.append(tx("st_next_paused") if state == "paused"
                         else tx("st_next_off"))
        else:
            lines.append(tx("st_next", s=int(due)))
        lines.append(tx("st_count", n=ENGINE.count))
        self.status_detail.configure(text="\n".join(lines))

        # The pause runs out on its own. The drop-down would go on claiming
        # "paused for 15 minutes" long after the app resumed - a label is not
        # allowed to be the state, it only shows it.
        if not ENGINE.paused() and self.pause_var.get() != tx("opt_not_paused"):
            self.pause_var.set(tx("opt_not_paused"))

    # --- the pulse bar ----------------------------------------------------

    def _start_bar(self, grace):
        """Set the animation loop going, unless it already is, and give the
        pulse `grace` seconds to begin."""
        self.bar_wait_until = max(self.bar_wait_until,
                                  time.monotonic() + grace)
        # What the pulse counter looked like BEFORE this one, so the loop can
        # tell "it has not started yet" from "it has been and gone" - see
        # _animate(). A pulse with no device to play on takes no time at all
        # and would otherwise be indistinguishable from nothing happening.
        self.bar_count_before = ENGINE.count
        if self.anim is None:
            self._animate()

    def _animate(self):
        """Redraws the pulse bar 25 times a second - but only while there is
        anything to show. A loop running all day would cost power in an app
        that does something once every three minutes.
        """
        self.anim = None
        if self.win is None or not self.win.winfo_exists():
            return
        now = time.monotonic()
        error, partly = None, False
        playing = ENGINE.playing()
        if playing is not None:
            done, span = playing
            # a 0.4 s pulse would otherwise be over before the eye caught it
            self.bar_full_until = now + 0.9
        elif now < self.bar_full_until:
            done = span = ENGINE.playing_span    # played, held full a moment
            error, partly = ENGINE.error_text(), ENGINE.partly
        elif now < self.bar_wait_until:
            done = span = 0.0                    # asked for, not started yet
            if ENGINE.count != self.bar_count_before:
                # It HAS run - and played nothing at all, because nothing is
                # ticked or every device on the list is unplugged. Silence is
                # the one thing the bar must not answer with: the pulse is
                # inaudible by design, so a button that produces no visible
                # result whatsoever looks broken, and both manuals promise
                # this bar turns red when something goes wrong.
                error, partly = ENGINE.error_text(), ENGINE.partly
        else:
            for bar in self.bars:
                bar.show(0.0, 0.0)               # back to an empty track
            return
        for bar in self.bars:
            bar.show(done, span, error, partly)
        self.anim = self.win.after(40, self._animate)

    def _tick(self):
        """Once a second: the countdown and the age of the last pulse have to
        carry their real age, not a number that looks current."""
        if self.win is None or not self.win.winfo_exists():
            return
        self._refresh_status()
        # A pulse the app sends by itself deserves the bar just as much as one
        # the user asked for - the loop is started a moment before it is due.
        due = ENGINE.due_in()
        if ENGINE.playing() is not None or (due is not None and due <= 1.0):
            self._start_bar(2.0)
        # the "start at logon" switch can be changed outside the app
        if self.sw_autostart.on != autostart_enabled():
            self.sw_autostart.on = autostart_enabled()
            self.sw_autostart.redraw()
        self.ticker = self.win.after(1000, self._tick)


def find_output_chosen(name, chosen):
    """Is this device among the ones the user ticked?"""
    wanted = _key(name)
    return any(_key(n) == wanted for n in chosen)


# ---------------------------------------------------------------- tray icon

def icon_image(color, size=64, shown_at=None):
    """A speaker with sound waves - THE app icon, in one place.

    The tray asks for it at 64 px; tools\\make_icons.py asks for it big and
    saves it as keep_alive.ico, which is what the Start menu, the desktop
    shortcut and the window title use. One drawing, because two of them is how
    the tray and the Start menu came to look like two different programs.

    The geometry is written for 64 px and scaled from there, so asking for 64
    gives exactly the numbers this icon always had.

    shown_at: how big the result will actually be DISPLAYED, when that is not
    `size` - a frame drawn at 4x and scaled down for smoothness. It decides
    how much detail survives, which is not the same question as how many
    pixels are being drawn on.
    """
    shown = shown_at or size

    def p(v):
        return v * size / 64

    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.ellipse((p(2), p(2), p(62), p(62)), fill=color)
    white = (255, 255, 255, 255)
    # A wave thinner than about two DISPLAYED pixels comes out as a grey
    # smear, so the line has a floor expressed in those pixels. At 64 and
    # above it never bites (3 px there either way), which is why the tray icon
    # is unchanged to the pixel.
    stroke = max(math.ceil(p(3)), math.ceil(size * 2.2 / shown))
    d.rectangle((p(17), p(26), p(25), p(38)), fill=white)      # the box
    d.polygon([(p(25), p(26)), (p(36), p(16)),
               (p(36), p(48)), (p(25), p(38))], fill=white)    # the cone
    d.arc((p(34), p(20), p(48), p(44)), 300, 60,
          fill=white, width=stroke)                            # near wave
    # Below 40 displayed pixels the gap between the two waves is thinner than
    # the waves themselves, so drawing both turns them into one blob - the
    # small sizes get a single wave instead. Seen on a magnified sheet of
    # every size, not calculated.
    if shown >= 40:
        d.arc((p(34), p(13), p(55), p(51)), 305, 55,
              fill=white, width=stroke)                        # far wave
    return img


# One entry per state ENGINE.state() can return - all FIVE of them. The
# tray was left with four when "partial" was added, and the missing key threw
# a KeyError out of refresh() that killed the whole watch() loop.
COLORS = {"ok": (34, 160, 80), "paused": (214, 158, 46),
          "off": (120, 120, 120), "partial": (222, 116, 24),
          "error": (198, 60, 60)}


class TrayIcon:
    def __init__(self, root, settings):
        self.root = root
        self.settings = settings
        self.state = None
        self._signature = None
        self._last_trouble = None   # so one fault is not logged every 2 s
        self.icon = pystray.Icon("keep_alive", icon_image(COLORS["ok"]),
                                 APP_NAME, menu=self._menu())

    def trouble(self, message):
        """Report a tray failure - but only when it is a NEW one.

        refresh() is retried every two seconds, so a fault that does not clear
        would write some 43 000 identical lines a day and push the real
        history out through the 2 MB rotation. Said once, and again once it
        has changed or come back after a good refresh.
        """
        if message != self._last_trouble:
            self._last_trouble = message
            log(message)

    def _menu(self):
        # The item texts are functions, not finished strings: pystray calls
        # them when the menu is opened, so a language switch takes effect on
        # its own and half the menu cannot stay in the original language.
        def toggle_active(icon, item):
            CFG["active"] = not CFG.get("active", True)
            save_cfg(CFG)
            log(f"Setting 'active' = {CFG['active']}")
            ENGINE.wake.set()
            self.root.after(0, self._after_change)

        def pulse_now(icon, item):
            ENGINE.request_pulse()
            # If the window happens to be open, its bar has to show this pulse
            # as well - a pulse from the menu is the same pulse. Through
            # root.after, because the tray runs in its own thread and Tk may
            # only be touched from the thread its loop runs in.
            self.root.after(0, self._after_pulse)

        def pause_for(minutes):
            def action(icon, item):
                ENGINE.pause(minutes)
                self.root.after(0, self._after_change)
            return action

        def open_settings(icon, item):
            # Tk may only be touched from the thread its loop runs in - the
            # tray runs in its own.
            self.root.after(0, self.settings.open)

        def quit_app(icon, item):
            quit_by_user("Quit from the tray icon.")
            self.root.after(0, self.root.quit)

        pause_menu = pystray.Menu(
            pystray.MenuItem(lambda item: tx("opt_not_paused"), pause_for(0)),
            *[pystray.MenuItem((lambda m: lambda item: pause_label(m))(m),
                               pause_for(m)) for m in Settings.PAUSES])

        return pystray.Menu(
            pystray.MenuItem(lambda item: tx("tray_active"), toggle_active,
                             checked=lambda item: bool(CFG.get("active", True))),
            pystray.MenuItem(lambda item: tx("tray_pulse_now"), pulse_now),
            pystray.MenuItem(lambda item: tx("tray_pause"), pause_menu),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem(lambda item: tx("tray_settings"), open_settings,
                             default=True),
            pystray.MenuItem(lambda item: tx("tray_quit"), quit_app))

    def _after_change(self):
        self.refresh()
        if self.settings.win:
            self.settings._refresh_status()

    def _after_pulse(self):
        if self.settings.win:
            self.settings._start_bar(3.0)
            self.settings._refresh_status()

    def refresh(self):
        """Repaint the icon and the tooltip - but only when something really
        changed. Rebuilding the menu every couple of seconds makes it flicker
        while it is open, and there is nothing to see anyway."""
        state = ENGINE.state()
        signature = (state, texts.language(), bool(CFG.get("active", True)),
                     int(ENGINE.paused() // 60))
        if signature == self._signature:
            return
        icon_changed = state != self.state
        try:
            # The same five states as COLORS, and for the same reason.
            label = {"ok": tx("st_running"), "off": tx("st_off"),
                     "partial": tx("st_partial"), "error": tx("st_error"),
                     "paused": tx("st_paused", time=datetime.fromtimestamp(
                         time.time() + ENGINE.paused()).strftime("%H:%M"))}[
                             state]
            if icon_changed:
                self.icon.icon = icon_image(COLORS[state])
            self.icon.title = f"{APP_NAME} — {label}"
            self.icon.update_menu()
        except Exception as error:
            self.trouble(f"Could not refresh the tray icon: {error}")
        else:
            # Remembered only once it ALL really went through. Stored before
            # the try - as it was - a failure inside would be recorded as
            # "already shown", the next tick would return early at the
            # signature check, and the icon would stay wrong for good.
            self._signature, self.state = signature, state
            self._last_trouble = None

    def start(self):
        threading.Thread(target=self.icon.run, daemon=True).start()


# ---------------------------------------------------------------- main

def watch(root, tray):
    """Keeps the tray icon in step with what the engine is doing.

    The refresh is guarded so that ONE bad tick cannot end the loop: the
    rescheduling below is what keeps the tray alive, and an exception on the
    way there used to leave the icon frozen until the app was restarted -
    with no message anywhere, because a windowed build has no console.
    """
    try:
        tray.refresh()
    except Exception as error:
        # refresh() reports its own trouble; this catches only what it could
        # not. Same wording, same de-duplication, one place to change it.
        tray.trouble(f"Could not refresh the tray icon: {error}")
    root.after(2000, watch, root, tray)


def crash_on_purpose(root):
    """--crash: each of the four ways the app can die, for tests\\test_crash.py.

    native reads address 0 through a ctypes field - that read is NOT guarded
    the way a ctypes function call is (which turns the access violation into
    OSError), so the process really dies below Python and Windows records it.
    """
    log(f"Test run (--crash {CRASH}).")
    if CRASH == "main":
        raise RuntimeError("crash on purpose (--crash main)")
    if CRASH == "tk":
        root.after(300, lambda: 1 / 0)
    elif CRASH == "thread":
        def die():
            raise RuntimeError("crash on purpose (--crash thread)")
        threading.Thread(target=die, name="crash-test", daemon=True).start()
    elif CRASH == "native":
        root.after(300, lambda: ctypes.c_int.from_address(0).value)


def main():
    # First of all, before ANY branch returns: --pulse and --autostart both
    # end without a window and without reaching the start line below, so
    # anything load_cfg() had to complain about would have gone unsaid - and
    # a --pulse running on the defaults sends the tone to the wrong output
    # while both manuals promise the app says so.
    log_pending_problems()

    # This is how the installer will ask for the task to be created - so that
    # ONE piece of code registers it and the two cannot drift apart.
    if "--autostart-on" in sys.argv or "--autostart-off" in sys.argv:
        ok = autostart_set("--autostart-on" in sys.argv)
        return 0 if ok == ("--autostart-on" in sys.argv) else 1

    if "--stay-off" in sys.argv:
        # "Start the app" was unticked at the end of the installation. The
        # task would do it within minutes, so this counts as a quit: the app
        # comes at the next sign-in, as "start at logon" says. Asked of the
        # app, like the task, because it knows where its data belongs.
        quit_by_user("The installer was told not to start the app.")
        return 0

    if PULSE_ONLY:
        # one pulse, no window, no tray - for a quick check that the sound
        # really comes out of the right speakers
        error = ENGINE.send(" (--pulse)")
        return 1 if error else 0

    waited = False
    if not CRASH and already_running():
        if SCHEDULED:
            return 0        # started a moment after the check at the top
        waited = wait_for_a_quitting_copy()
        if not waited:
            log("The app is already running - not starting a second instance.")
            if not NO_DIALOG:
                user32.MessageBoxW(0, tx("msg_already_running"), APP_NAME, 0x40)
            return 0

    in_use = data_folder_in_use()
    # The copy waited for lets go of its two locks one after the other.
    until = time.monotonic() + (2 if waited else 0)
    while in_use and time.monotonic() < until:
        time.sleep(0.1)
        in_use = data_folder_in_use()
    if CRASH and in_use is not False:
        # Not a word into that log: it belongs to the copy already running
        # (most likely the installed app), and a test leaves it alone.
        print(f"--crash refused: the data folder {DATA} is in use.")
        return 3
    if in_use:
        log("Another copy is using this data folder - not starting.")
        return 0

    log("=" * 50)
    log(f"Start. Every {CFG['interval_s']} s: {CFG['freq_hz']} Hz, "
        f"{CFG['amp_percent']} %, {CFG['duration_s']} s.")
    if SCHEDULED:
        log("Started by Task Scheduler" + (
            "." if just_signed_in() else ": the app was not running."))
    if SOUND_START_ERROR is not None:
        log("The audio library did not start at the first attempt: "
            f"{SOUND_START_ERROR}")
    if not CRASH:
        try:
            startup.forget_the_quit(DATA)
        except OSError as error:
            log("Task Scheduler will not restart the app after a crash, the "
                f"note that it was quit could not be deleted: {error}")
    start_crash_trace()

    root = tk.Tk()
    install_crash_hooks(root)
    root.withdraw()
    settings = Settings(root)
    tray = TrayIcon(root, settings)
    settings.tray = tray
    # So the window has a list even if the first pulse gets stuck opening its
    # output.
    outputs_for_window()
    tray.start()
    threading.Thread(target=watch_session_end, name="session-end",
                     daemon=True).start()
    ENGINE.start()
    if getattr(sys, "frozen", False):
        # Run from the sources, the program Windows records is pythonw.exe
        # of the .venv, shared with tools\tune.py - its crashes are not ours.
        # In a thread of its own, after the icon and the engine: the two
        # system tools have 20 s each, and a slow answer must not hold up
        # the first pulse.
        threading.Thread(target=report_windows_crashes, name="crash-records",
                         daemon=True).start()
    root.after(500, watch, root, tray)
    if SHOW_AT_START:
        root.after(200, settings.open)
    if QUIT_AFTER:
        root.after(int(QUIT_AFTER * 1000), root.quit)
    if CRASH:
        crash_on_purpose(root)
    root.mainloop()

    ENGINE.stop.set()
    ENGINE.wake.set()
    if settings.win is not None and settings.win.winfo_exists():
        settings.win.withdraw()     # gone at once, not after the pulse below
        root.update_idletasks()
    try:
        tray.icon.stop()
    except Exception:
        # Swallowed on purpose: we are on the way out, the window has already
        # closed and pystray has nothing left to stop that matters. Reporting
        # it would mean a message about a failure to tidy up an icon the user
        # can no longer see - and there is nowhere left to show it anyway.
        pass
    # The pulse going out is let finish: cut off it can click, and leaving
    # while the audio library is in use by another thread can crash on the way.
    ENGINE.join(ENGINE.QUIT_WAIT_S)
    if ENGINE.is_alive():
        say_ended("Ended without waiting for a pulse that would not finish.")
        # No clean-up on purpose: it would restart the library under the
        # thread that is still stuck inside it.
        os._exit(0)
    say_ended()
    return 0


if __name__ == "__main__":
    sys.exit(main())
