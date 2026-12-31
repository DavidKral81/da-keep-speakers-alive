"""Checks of everything that can be checked without sound and without a window.

Run before every release:

    .venv\\Scripts\\python.exe tests\\test_logic.py

Every check here comes in two: one case that must pass and one that must make
it complain. A check nobody ever tried to break looks exactly the same in the
report as a check that does not work at all.
"""

import ctypes
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import types
from ctypes import wintypes
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "windows"))
sys.path.insert(0, str(ROOT / "tools"))

# Before the import, not after it: the app reads its settings while it is
# being imported, and writes the shipped template out when there are none.
TEST_DATA = Path(tempfile.gettempdir()) / "da-keep-speakers-alive-test-data"
TEST_DATA.mkdir(exist_ok=True)
(TEST_DATA / "config.json").unlink(missing_ok=True)
os.environ["DKSA_DATA_DIR"] = str(TEST_DATA)

import keep_alive as K                                  # noqa: E402
import startup                                          # noqa: E402
import texts                                            # noqa: E402
import tune                                             # noqa: E402

# Neither the log nor the settings belong to a test run. Run from source the
# app keeps both next to the sources, so a test run wrote into the real log and
# could save the real config.json - and if the app happened to be running, that
# save would put back the settings as they were when the test started, undoing
# whatever the user had just changed in the window.
#
# Redirecting is better than switching the writing off: both paths stay
# covered, and the checks below read the redirected files back to prove it.
K.LOG_PATH = Path(tempfile.gettempdir()) / "da-keep-speakers-alive-test.log"
K.LOG_PATH.unlink(missing_ok=True)
K.CFG_PATH = Path(tempfile.gettempdir()) / "da-keep-speakers-alive-test.json"

FAILED = []

# What a stand-in play() hands back, in the shape the real one does:
# (opening, writing, latency) in seconds. A stand-in is a caller of that
# contract like any other, so it has to answer in the same shape - a double
# left returning None is how a signature change gets through the tests and
# breaks only in the app.
FAKE_TIMING = (0.02, 0.41, 0.110)


def check(name, condition, detail=""):
    print(f"  {'ok  ' if condition else 'FAIL'}  {name}"
          + (f"   {detail}" if detail and not condition else ""))
    if not condition:
        FAILED.append(name)


# ------------------------------------------------------------ the pulse

def test_pulse():
    print("pulse")
    samplerate = 48000
    wave = K.make_pulse(freq=20, amp_percent=1.0, duration=0.4, fade=0.05,
                        samplerate=samplerate)
    check("length matches the duration", len(wave) == int(0.4 * samplerate),
          f"{len(wave)}")
    check("float32 (what the stream wants)", wave.dtype == np.float32,
          str(wave.dtype))
    peak = float(np.max(np.abs(wave)))
    check("peak is the requested 1 %", abs(peak - 0.01) < 0.0005, f"{peak:.5f}")
    check("starts and ends at silence (the fade)",
          abs(float(wave[0])) < 1e-6 and abs(float(wave[-1])) < 1e-6,
          f"{wave[0]:.6f} .. {wave[-1]:.6f}")

    # The counter-case: without a fade the burst ends on a step, and that is
    # the click the fade exists to prevent. The length must NOT be a whole
    # number of periods - 0.4 s at 20 Hz ends at the zero crossing by itself
    # and would make even an unfaded pulse look harmless.
    hard = K.make_pulse(20, 1.0, 0.4125, 0.0, samplerate)
    check("without a fade the edge really is a step",
          abs(float(hard[-1])) > 1e-4, f"{hard[-1]:.6f}")

    # a fade longer than the pulse must not eat it whole
    short = K.make_pulse(20, 1.0, 0.02, 0.5, samplerate)
    check("fade is clamped to the pulse length",
          len(short) == int(0.02 * samplerate) and float(np.max(short)) > 0)

    check("8 periods at 20 Hz / 0.4 s", K.periods(20, 0.4) == 8.0)
    check("a pulse too short for the frequency is spotted",
          K.periods(10, 0.1) < 2)
    # The window warns below two periods. A warning that no combination on
    # offer can reach guards nothing at all - so check that one exists, and
    # that the default is nowhere near it.
    reachable = min(K.periods(f, d) for f in K.Settings.FREQS
                    for d in K.Settings.DURATIONS)
    check("the too-short warning is reachable from the offered options",
          reachable < 2, f"the shortest combination is {reachable:g} periods")
    check("the default setting is far from the warning",
          K.periods(K.DEFAULTS["freq_hz"], K.DEFAULTS["duration_s"]) >= 4)

    # The buffer. Left to PortAudio it came out at 22 ms on WASAPI shared mode
    # and crackled the whole way through every pulse, at any frequency and any
    # volume, while music through the same speakers was clean. Measured by ear
    # on a 4 s tone: 22 ms crackles, 60 ms and up is clean.
    check("the buffer is well clear of the size that crackled",
          K.BUFFER_S >= 0.06, f"{K.BUFFER_S} s")
    # tune.py plays through sd.play() rather than an OutputStream, so it is a
    # second copy of this number. A measuring tool quietly using a different
    # buffer than the app would report on something the app never plays.
    check("the measuring tool buffers exactly like the app",
          tune.BUFFER_S == K.BUFFER_S, f"tune {tune.BUFFER_S} vs app {K.BUFFER_S}")


def test_silence_around_the_pulse():
    """A pulse right at the edge of its stream clicked; the same pulse with a
    second of silence on both sides did not. What is checked is what reaches
    the stream, for the app and for the measuring tool."""
    print("silence around the pulse")
    samplerate = 48000
    wave = K.make_pulse(20, 1.0, 0.4, 0.05, samplerate)
    streams = []

    class Stream:
        latency = 0.0

        def __init__(self, **kw):
            self.blocks = []
            streams.append(self)

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def write(self, data):
            self.blocks.append(np.array(data))

    def edges(data):
        """Seconds of silence before and after the sound. The pulse itself
        begins and ends on a zero sample, hence the tolerance below."""
        loud = np.flatnonzero(np.any(data != 0, axis=1))
        return loud[0] / samplerate, (len(data) - 1 - loud[-1]) / samplerate

    device = {"name": "Speakers", "index": 0, "samplerate": samplerate,
              "channels": 2}
    engine = K.ENGINE
    saved_stream, saved_play = K.sd.OutputStream, K.play
    saved_targets, saved_state = K.targets, K.endpoint_state
    saved_sd_play, saved_cfg = tune.sd.play, dict(K.CFG)
    saved_tune = (tune.resolve_device, tune.device_output_setup)
    saved_engine = {name: getattr(engine, name) for name in (
        "gains", "error_items", "retries", "seen", "muted", "playing_span",
        "playing_from", "last_at", "last_wall", "count", "scanned_at",
        "partly")}
    try:
        K.sd.OutputStream = Stream
        K.play(device, wave)
        check("one pulse is one stream and one write",
              len(streams) == 1 and len(streams[0].blocks) == 1,
              [len(one.blocks) for one in streams])
        data = np.concatenate(streams[0].blocks)
        before, after = edges(data)
        check("a second of silence goes out before the pulse",
              abs(before - 1.0) < 0.001, f"{before:.4f} s")
        check("and a second after it", abs(after - 1.0) < 0.001,
              f"{after:.4f} s")
        start = (len(data) - len(wave)) // 2
        middle = data[start:start + len(wave)]
        check("the pulse between them is untouched, on both channels",
              data.shape[1] == 2 and np.array_equal(middle[:, 0], wave)
              and np.array_equal(middle[:, 1], wave), data.shape)

        # The window draws its bar for playing_span. Leaving the silence out
        # would finish the bar while the pulse was still on its way.
        spans = []

        def record(device, wave):
            spans.append(engine.playing_span)
            return FAKE_TIMING

        K.play = record
        K.targets = lambda devices=None: ([device, dict(device, index=1)], [])
        K.endpoint_state = lambda: (set(), set(), {})
        K.CFG.update(active=True, log=True, amp_correction=False,
                     duration_s=0.4)
        engine.send(" (test)")
        whole = 2 * (len(data) / samplerate + K.BUFFER_S)
        check("the bar lasts for all of it, on every device",
              len(spans) == 2 and abs(spans[0] - whole) < 0.001,
              f"{spans} vs {whole}")

        # The tool has to play what the app plays, or it measures something
        # else. Its countable beeps are the exception: silence between them
        # would change what --check counts.
        sent = []
        tune.sd.play = lambda data, **kw: sent.append(np.array(data))
        tune.play(wave, samplerate, 0, 2, quiet=tune.QUIET_S)
        check("the measuring tool sends the pulse exactly like the app",
              np.array_equal(sent[0], data), sent[0].shape)
        sent.clear()
        tune.play(wave, samplerate, 0, 2)
        check("and leaves the countable beeps alone",
              len(sent[0]) == len(wave), len(sent[0]))
        # Through the commands themselves: that is where the silence is asked
        # for, and forgetting it there would measure the bare pulse again.
        tune.resolve_device = lambda spec: 0
        tune.device_output_setup = lambda index: (samplerate, 2, "Speakers")
        for command in (["--tone"], ["--keepalive", "--minutes", "0.000001"]):
            sent.clear()
            tune.main(command)
            check(f"{command[0]} sends the silence too",
                  len(sent) == 1 and len(sent[0]) == len(data),
                  [len(one) for one in sent])
    finally:
        K.sd.OutputStream, K.play = saved_stream, saved_play
        K.targets, K.endpoint_state = saved_targets, saved_state
        tune.sd.play = saved_sd_play
        K.CFG.clear()
        K.CFG.update(saved_cfg)
        tune.resolve_device, tune.device_output_setup = saved_tune
        for name, value in saved_engine.items():
            setattr(engine, name, value)


# ------------------------------------------------------------ pulse bar

def test_pulse_bar():
    """The bar under the "try a pulse" button reads the engine clock. What is
    checked here is that it can never show a number the pulse does not have."""
    print("pulse bar")
    import time
    engine = K.ENGINE
    saved = (engine.playing_from, engine.playing_span)
    try:
        engine.playing_from, engine.playing_span = 0.0, 0.0
        check("nothing playing -> the bar has nothing to show",
              engine.playing() is None)

        engine.playing_from = time.monotonic() - 0.5
        engine.playing_span = 2.0
        done, span = engine.playing()
        check("halfway through a 2 s pulse", 0.4 < done < 0.7 and span == 2.0,
              f"{done:.2f} / {span}")

        # the counter-case: the engine thread can be held up (a device that
        # takes its time opening), and the bar must stop at the end, not run on
        engine.playing_from = time.monotonic() - 10
        done, span = engine.playing()
        check("a late pulse does not run past its own length", done == span,
              f"{done} / {span}")

        # no device selected -> nothing is playing, so the bar must not fill
        # (and the length must not be divided by zero anywhere)
        engine.playing_from, engine.playing_span = time.monotonic(), 0.0
        check("a burst with no device shows nothing at all",
              engine.playing() is None)
    finally:
        engine.playing_from, engine.playing_span = saved

    texts.set_language("cs")
    check("the time keeps one decimal", K.seconds_text(1.0) == "1,0",
          K.seconds_text(1.0))
    check("and it is not the same as the plain number",
          K.number(1.0) == "1", K.number(1.0))
    texts.set_language("en")
    check("English keeps the decimal point here too",
          K.seconds_text(0.4) == "0.4", K.seconds_text(0.4))
    texts.set_language(K.CFG.get("language", "cs"))


def test_pulse_failure_clears_the_bar():
    """A failed pulse must leave the bar idle - a bar stuck at half would keep
    claiming that something is still playing."""
    print("a failed pulse")
    engine = K.ENGINE
    saved_play, saved_targets = K.play, K.targets
    saved_log, saved_error = K.CFG.get("log", True), list(engine.error_items)
    try:
        K.CFG["log"] = True             # goes to the redirected file, not the app's
        K.targets = lambda devices=None: (
            [{"index": 0, "name": "Test device", "samplerate": 48000,
              "channels": 2}], [])

        def refuses(device, wave):
            raise RuntimeError("the device refused")
        K.play = refuses

        error = engine.send(" (test)")
        check("the failure is reported, not swallowed",
              error and "refused" in error, str(error))
        check("and the bar goes back to idle", engine.playing() is None,
              str(engine.playing()))
        # The failure has to survive as far as the file, not only as far as
        # the return value - the log is where anyone looks first.
        written = (K.LOG_PATH.read_text(encoding="utf-8")
                   if K.LOG_PATH.exists() else "")
        check("and it reached the log file, not just the return value",
              "refused" in written, f"{K.LOG_PATH} holds {len(written)} chars")
        check("which is NOT the app's own log",
              K.LOG_PATH != K.DATA / "keep_alive.log", str(K.LOG_PATH))
    finally:
        K.play, K.targets = saved_play, saved_targets
        K.CFG["log"] = saved_log
        engine.error_items = saved_error


# ------------------------------------------------------------ devices

FAKE = [
    {"index": 3, "name": "Reproduktory (4 - USB Advanced Audio Device)",
     "samplerate": 48000, "channels": 2},
    {"index": 7, "name": "Sluchátka (ØMNI USB+)",
     "samplerate": 48000, "channels": 2},
]


def test_devices():
    print("devices")
    check("exact name is found",
          K.find_output("Sluchátka (ØMNI USB+)", FAKE)["index"] == 7)
    check("a different USB port still matches",
          K.find_output("Reproduktory (9 - USB Advanced Audio Device)",
                        FAKE)["index"] == 3)
    check("a device that is not there is not invented",
          K.find_output("Reproduktory (Realtek(R) Audio)", FAKE) is None)
    # Windows also puts the number in FRONT of the name, not only in brackets
    check("a number in front of the name is ignored too",
          K._key("3 - MON27X (AMD High Definition Audio Device)")
          == K._key("7 - MON27X (AMD High Definition Audio Device)"))
    check("but two different devices still do not match",
          K._key("3 - MON27X (AMD High Definition Audio Device)")
          != K._key("3 - MON27X (Realtek(R) Audio)"))

    saved = dict(K.CFG)
    try:
        K.CFG["use_default_device"] = False
        K.CFG["devices"] = ["Reproduktory (9 - USB Advanced Audio Device)"]
        chosen, missing = K.targets(FAKE)
        check("the chosen device is played to",
              [d["index"] for d in chosen] == [3] and missing == [])

        K.CFG["devices"] = ["Speakers of a machine long gone"]
        chosen, missing = K.targets(FAKE)
        check("a missing device is REPORTED, not skipped in silence",
              chosen == [] and missing == ["Speakers of a machine long gone"])
    finally:
        K.CFG.clear()
        K.CFG.update(saved)


def test_the_measuring_tool_finds_the_default():
    """tune.py has to mean the same speakers by "the default" as the app does.

    sd.default.device answers for MME, PortAudio's default host API, whose
    numbering is not WASAPI's - so --list marked nothing, and --tone without
    --device played through MME. A stand-in PortAudio, because on the real
    machine the two indices could happen to agree and hide the difference.
    """
    print("measuring tool: default output")
    import contextlib
    import io
    import types

    devices = [
        {"name": "Speakers (MME)", "hostapi": 0, "max_output_channels": 2,
         "default_samplerate": 44100},
        {"name": "Monitor (WASAPI)", "hostapi": 1, "max_output_channels": 2,
         "default_samplerate": 48000},
        {"name": "Speakers (WASAPI)", "hostapi": 1, "max_output_channels": 2,
         "default_samplerate": 48000},
    ]
    apis = [{"name": "MME", "default_output_device": 0},
            {"name": "Windows WASAPI", "default_output_device": 2}]

    def query_devices(index=None):
        return devices if index is None else devices[index]

    def query_hostapis(index=None):
        return apis if index is None else apis[index]

    fake = types.SimpleNamespace(
        query_devices=query_devices, query_hostapis=query_hostapis,
        default=types.SimpleNamespace(device=(None, 0)))
    saved_sd = tune.sd
    try:
        tune.sd = fake
        check("without --device the tool plays to the WASAPI default",
              tune.resolve_device(None) == 2, tune.resolve_device(None))
        listing = io.StringIO()
        with contextlib.redirect_stdout(listing):
            tune.cmd_list(types.SimpleNamespace(all=False))
        # Each device takes two lines; the mark ends the second one.
        lines = listing.getvalue().splitlines()
        marked = [lines[i - 1] for i, line in enumerate(lines)
                  if "system default" in line]
        check("and --list marks that one",
              len(marked) == 1 and "Speakers (WASAPI)" in marked[0],
              listing.getvalue())
    finally:
        tune.sd = saved_sd


def test_start_at_logon_says_what_really_happened():
    """Switching start-at-logon off has to say so only when it IS off.

    The task runs with the highest privileges, so a copy started without them
    may not be allowed to delete it. The log said "disabled" whatever
    happened, and the switch in the window flipped back on with no word why.
    The scheduler is stood in for - a test must never touch the real task.
    """
    print("start at logon")
    saved = (K._quiet, K._autostart, K.NO_DIALOG, K.CFG.get("log"))
    task = {"there": True, "deletable": False}
    asked = []

    def scheduler(command):
        asked.append(command)
        if "/Delete" in command:
            if task["deletable"]:
                task["there"] = False
            return task["deletable"]
        return task["there"]                  # /Query

    def written():
        return K.LOG_PATH.read_text(encoding="utf-8")

    try:
        K._quiet = scheduler
        K.NO_DIALOG = True
        K.CFG["log"] = True
        K.LOG_PATH.write_text("", encoding="utf-8")
        result = K.autostart_set(False)
        check("a task that would not go is not logged as gone",
              "Start at logon disabled." not in written(), written())
        check("but as not switched off", "could NOT be disabled" in written(),
              written())
        check("and the switch reports it still on", result is True, result)
        check("the stand-in, not the real scheduler, was asked",
              any("/Delete" in c for c in asked), asked)
        task["deletable"] = True
        K.LOG_PATH.write_text("", encoding="utf-8")
        result = K.autostart_set(False)
        check("a task that went is logged as switched off",
              "Start at logon disabled." in written()
              and "NOT" not in written(), written())
        check("and the switch reports it off", result is False, result)
    finally:
        K._quiet, K._autostart, K.NO_DIALOG, K.CFG["log"] = saved

    # A command that cannot even be started is not the same answer as a
    # command that said no - and it must leave a trace of which it was.
    saved_run = K.subprocess.run

    def cannot_start(*args, **kwargs):
        raise OSError("pretend the shell is not there")

    try:
        K.subprocess.run = cannot_start
        K.CFG["log"] = True
        K.LOG_PATH.write_text("", encoding="utf-8")
        answer = K._quiet('schtasks /Query /TN "x"')
        check("a command that cannot start answers no",
              answer is False, answer)
        check("and says why in the log",
              "pretend the shell is not there" in written(), written())
    finally:
        K.subprocess.run = saved_run
        K.CFG["log"] = saved[3]


def test_what_a_missing_device_reports():
    """An unplugged device must be reported as unplugged - and as nothing else.

    The app once said both "no device is selected" AND "device X is
    not connected" in the same breath, and the first half was simply untrue.
    The counter-case is right below it: with nothing selected the plea to pick
    a device has to stay, or the fix would have silenced a real message.

    The log line is checked as well, because it is what a bug report is built
    from and it has to read the same on every machine - English, whatever the
    window is showing.
    """
    print("what a missing device reports")
    engine = K.ENGINE
    saved_targets, saved_log, saved_play = K.targets, K.log, K.play
    saved_error, saved_partly = list(engine.error_items), engine.partly
    saved_cfg = dict(K.CFG)
    saved_language = texts.language()
    saved_pause = engine.paused_until
    written = []
    try:
        K.log = written.append          # keeps the test out of the real log
        texts.set_language("cs")
        # state() looks at the main switch and at the pause BEFORE it looks at
        # anything that went wrong, and both come from the user's own settings
        # file. With "Keep the speakers awake" off, the checks below would get
        # "off" instead of "error" and fail for a reason that has nothing to do
        # with missing devices. Third time this bites - see CFG["log"] and the
        # retry test.
        K.CFG["active"] = True
        engine.paused_until = 0.0
        gone = "Speakers of a machine long gone"

        K.CFG["use_default_device"] = False
        K.CFG["devices"] = [gone]
        K.targets = lambda devices=None: ([], [gone])
        error = engine.send(" (test)") or ""
        check("an unplugged device is reported as unplugged",
              "není připojené" in error, error)
        check("and NOT as \"nothing is selected\" as well",
              "Není vybrané" not in error, error)
        check("the log says it in English, not in the window's language",
              written and "is not connected" in written[-1]
              and "není" not in written[-1], str(written[-1:]))

        check("nothing played, so this is a real failure",
              engine.state() == "error", engine.state())
        check("and the log does not claim anything went out",
              "->" not in written[-1], written[-1])

        # The reported case: the default device DID get the pulse, one saved
        # device did not - and the window announced "the last pulse could not
        # be played", which is simply untrue.
        K.CFG["devices"] = [gone]
        K.targets = lambda devices=None: (
            [{"index": 0, "name": "Works", "samplerate": 48000,
              "channels": 2}], [gone])
        K.play = lambda device, wave: FAKE_TIMING
        error = engine.send(" (test)") or ""
        check("a pulse that reached SOME devices is not called a failure",
              engine.state() == "partial", engine.state())
        check("and the reason is still there to read",
              "není připojené" in error, error)

        # The log was the last output still calling this a total failure. In
        # a real log it produced twenty lines that read like
        # twenty dead pulses, while the pulse was in fact going out to the
        # default device the whole time - and the log is what a bug report is
        # built from.
        check("the log names what DID play, not only what did not",
              "-> Works" in written[-1], written[-1])
        check("and names the trouble on the same line",
              "problems:" in written[-1] and "is not connected" in written[-1],
              written[-1])

        # The reason has to FOLLOW the flag, not stay in the language it was
        # built in. It used to be glued into a sentence the moment the pulse
        # failed, so after a switch the headline was English and the line
        # under it Czech - until the next pulse, and for ever while the app
        # was off or paused.
        texts.set_language("en")
        check("and it follows a language switch instead of staying behind",
              "is not connected" in (engine.error_text() or ""),
              engine.error_text())
        texts.set_language("cs")

        K.CFG["devices"] = []
        K.targets = lambda devices=None: ([], [])
        error = engine.send(" (test)") or ""
        check("with nothing selected the plea to pick a device stays",
              "Není vybrané" in error, error)
    finally:
        K.targets, K.log, K.play = saved_targets, saved_log, saved_play
        engine.error_items, engine.partly = saved_error, saved_partly
        engine.paused_until = saved_pause
        K.CFG.clear()
        K.CFG.update(saved_cfg)
        texts.set_language(saved_language)


def test_retry_after_a_failed_pulse():
    """A pulse that failed must be retried in seconds, not one interval later.

    From the real log: the machine woke at 20:02, the USB dock was not back
    yet, the pulse failed - and the next attempt was at 20:07, by which time
    the device had been ready for minutes and the speakers had been silent
    the whole while.

    The counter-cases matter as much as the case: a successful pulse has to go
    back to the user's interval (or the app would pulse every ten seconds for
    ever), and a device that never comes back must stop being retried (or it
    would fill the log at that rate).
    """
    print("retrying a pulse that went wrong")
    engine = K.ENGINE
    saved = (engine.retries, list(engine.error_items), engine.last_at,
             engine.partly)
    saved_cfg = dict(K.CFG)
    saved_pause = engine.paused_until
    saved_follow = engine.follow_up
    saved_targets, saved_log, saved_play = K.targets, K.log, K.play
    try:
        K.CFG["interval_s"] = 300
        # gap() answers for the follow-up as well, and a pulse owed from an
        # earlier test would shorten every figure below.
        engine.follow_up = 0
        # Both of these decide due_in() before the gap ever gets a say, and
        # both come from the user's real settings file. With the main switch
        # off due_in() returns None and the check below would blow up on a
        # TypeError that has nothing to do with retries.
        K.CFG["active"] = True
        engine.paused_until = 0.0
        engine.last_at = K.time.monotonic()

        engine.error_items, engine.retries = [], 0
        check("a pulse that worked waits the whole interval",
              engine.gap() == 300, engine.gap())

        engine.error_items = [("err_no_device", {})]
        engine.retries = 1
        check("the first retry comes within seconds",
              engine.gap() == 10, engine.gap())
        check("and the countdown in the window says so too",
              0 < engine.due_in() <= 10, engine.due_in())
        engine.retries = 2
        check("the second waits a little longer", engine.gap() == 20,
              engine.gap())

        engine.retries = len(engine.RETRY_STEPS) + 1
        check("a device that never comes back stops being retried",
              engine.gap() == 300, engine.gap())

        # A retry must never be LONGER than the interval itself - at 30 s the
        # 60 s step would push the pulse further away than doing nothing.
        K.CFG["interval_s"] = 30
        engine.retries = 4
        check("a retry is never longer than the interval",
              engine.gap() == 30, engine.gap())

        # Everything above reads `retries`; nothing above WRITES it the way
        # the app does. Setting it by hand in a test and asking gap() about it
        # proves only that gap() can divide - with send() failing to count,
        # the retry would never happen in the first place and every check so
        # far would still pass.
        K.log = lambda line: None       # the failures below are on purpose
        engine.retries, engine.error_items = 0, []
        K.targets = lambda devices=None: ([], ["Speakers long gone"])
        engine.send(" (test)")
        check("a pulse that went wrong is counted as a retry",
              engine.retries == 1, engine.retries)
        engine.send(" (test)")
        check("and another one counts again", engine.retries == 2,
              engine.retries)
        K.targets = lambda devices=None: (
            [{"index": 0, "name": "Works", "samplerate": 48000,
              "channels": 2}], [])
        K.play = lambda device, wave: FAKE_TIMING
        engine.send(" (test)")
        check("a pulse that got through puts the count back to zero",
              engine.retries == 0, engine.retries)

        # The follow-up shortens the same gap, and the shorter of the two has
        # to win: both exist to stop the speakers being left asleep.
        K.CFG["interval_s"] = 300
        engine.error_items, engine.retries = [], 0
        engine.follow_up = 1
        # last_at is when the pulse ENDED, the promise is about when the next
        # one STARTS - so the length of the pulse has to come off.
        engine.playing_span = 2.5
        check("a pulse owed a second one starts FOLLOW_UP_S after the first",
              engine.gap() + 2.5 == engine.FOLLOW_UP_S, engine.gap())
        engine.playing_span = 60.0
        check("a burst longer than that is not followed back to back",
              engine.gap() == 1.0, engine.gap())
        engine.playing_span = 2.5
        # The last one owed shortens it exactly as much as the first: the count
        # says HOW MANY are still coming, never how far apart they are.
        engine.follow_up = engine.FOLLOW_UPS
        check("and the gap is the same whether one is owed or all of them",
              engine.gap() + 2.5 == engine.FOLLOW_UP_S, engine.gap())
        engine.error_items, engine.retries = [("err_no_device", {})], 1
        check("and a retry that is sooner still wins over it",
              engine.gap() == 10, engine.gap())
        # 10 s is as short as the interval goes - see interval().
        K.CFG["interval_s"] = 10
        engine.error_items, engine.retries = [], 0
        check("neither is ever stretched past the interval itself",
              engine.gap() == 10, engine.gap())
        engine.follow_up = 0
    finally:
        engine.playing_span = 0.0
        K.targets, K.log, K.play = saved_targets, saved_log, saved_play
        engine.retries, engine.error_items, engine.last_at, engine.partly = saved
        engine.paused_until = saved_pause
        engine.follow_up = saved_follow
        K.CFG.clear()
        K.CFG.update(saved_cfg)


def test_a_sleep_is_noticed():
    """After the machine wakes up the pulse has to go out at once.

    Two independent signs of a break are checked here, because neither one on
    its own holds on every machine - and a machine that shows neither would
    leave the speakers asleep until the interval ran out:

    - the wall clock running on while time.monotonic() does not. That is what
      happens where monotonic stands still through a sleep: twelve hours of
      standby in the real log went by as "a couple of minutes".
    - the time Windows says the machine has spent asleep going up. That is the
      only sign left where monotonic counts the sleep IN, which is what a
      real machine did: monotonic, perf_counter, QPC and
      GetTickCount64 all agreed, 31 703 s of standby included, so the drift
      above was zero and three wake-ups in a row went unnoticed.

    The counter-cases are what make these worth anything: an ordinary second
    must NOT be mistaken for a sleep, or the app would pulse every second for
    ever.
    """
    print("noticing that the machine was asleep")
    engine = K.ENGINE
    saved = (engine.woke_up, engine.clock_gap, engine.last_at,
             engine.paused_until, engine.slept)
    saved_slept = K.slept_since_boot
    try:
        engine.last_at = K.time.monotonic()

        # --- the wall clock drifting away from a monotonic clock that stopped
        # Held still, so that this half is decided by the drift alone.
        K.slept_since_boot = lambda: 1000.0
        engine.slept = 1000.0

        engine.woke_up = False
        engine.clock_gap = K.time.time() - K.time.monotonic()
        engine.check_for_a_break()
        check("an ordinary second is not mistaken for a sleep",
              engine.woke_up is False, engine.woke_up)

        # the wall clock ran on for an hour while monotonic did not
        engine.clock_gap = K.time.time() - K.time.monotonic() - 3600
        engine.check_for_a_break()
        check("an hour the monotonic clock slept through is noticed",
              engine.woke_up is True, engine.woke_up)

        # and having noticed it, the next reading must be clean again -
        # otherwise every following second would count as another wake-up
        engine.woke_up = False
        engine.check_for_a_break()
        check("and it is not reported a second time",
              engine.woke_up is False, engine.woke_up)

        # a clock put BACK (by hand, or by a time server) is not a wake-up
        engine.clock_gap = K.time.time() - K.time.monotonic() + 3600
        engine.check_for_a_break()
        check("a clock put back is not treated as a wake-up",
              engine.woke_up is False, engine.woke_up)

        # The age of the last pulse has to survive the sleep as well. It is
        # read off the monotonic clock while the time beside it comes from the
        # wall clock, so without a correction the window said "last pulse 63 s
        # ago (22:04)" at five in the morning.
        engine.last_at = K.time.monotonic()
        engine.clock_gap = K.time.time() - K.time.monotonic() - 3600
        engine.check_for_a_break()
        age = K.time.monotonic() - engine.last_at
        check("and the last pulse is then as old as it really is",
              3590 < age < 3610, age)

        # --- the sleep Windows counted, on a machine where monotonic did too
        # No drift at all from here on, so every check below is decided by the
        # figure Windows hands out and by nothing else.
        engine.last_at = K.time.monotonic()
        engine.clock_gap = K.time.time() - K.time.monotonic()
        engine.woke_up = False
        engine.slept = 1000.0

        K.slept_since_boot = lambda: 1000.0
        engine.check_for_a_break()
        check("a second with no sleep in it is not a wake-up either",
              engine.woke_up is False, engine.woke_up)

        K.slept_since_boot = lambda: 1000.0 + 3600
        engine.check_for_a_break()
        check("an hour of sleep the monotonic clock counted in is noticed",
              engine.woke_up is True, engine.woke_up)

        # Nothing to put right here: the monotonic clock ran through the sleep,
        # so the last pulse already reads as old as it really is. Moving it
        # back the way the drift branch does would age it twice.
        age = K.time.monotonic() - engine.last_at
        check("and the age of the last pulse is left alone", age < 60, age)

        engine.woke_up = False
        engine.check_for_a_break()
        check("and that sleep is not reported a second time",
              engine.woke_up is False, engine.woke_up)

        # Windows not answering must not stop the drift above from working,
        # and must not invent a wake-up of its own.
        K.slept_since_boot = lambda: None
        engine.check_for_a_break()
        check("a machine that will not say how long it slept is no wake-up",
              engine.woke_up is False, engine.woke_up)
        engine.clock_gap = K.time.time() - K.time.monotonic() - 3600
        engine.check_for_a_break()
        check("and the drift is still noticed while it stays quiet",
              engine.woke_up is True, engine.woke_up)

        # Quiet, then an answer: the sleep that went by while Windows said
        # nothing has to be counted in once it speaks again - and a quiet
        # spell with no sleep in it must not turn into one. Dropping the
        # reading fails the first, taking the silence for zero the second.
        engine.woke_up = False
        engine.clock_gap = K.time.time() - K.time.monotonic()
        engine.slept = 1000.0
        K.slept_since_boot = lambda: None
        engine.check_for_a_break()
        K.slept_since_boot = lambda: 1000.0 + 3600
        engine.check_for_a_break()
        check("a sleep Windows kept quiet about is counted in when it answers",
              engine.woke_up is True, engine.woke_up)

        engine.woke_up = False
        engine.slept = 1000.0
        K.slept_since_boot = lambda: None
        engine.check_for_a_break()
        K.slept_since_boot = lambda: 1000.0
        engine.check_for_a_break()
        check("and a quiet spell with no sleep in it is no wake-up",
              engine.woke_up is False, engine.woke_up)

        # Both signs at once: a monotonic clock that stops AND a Windows that
        # counts the sleep. The drift has to decide, because only its branch
        # moves the last pulse back - so the age comes out right once, not
        # twice and not never.
        engine.woke_up = False
        engine.last_at = K.time.monotonic()
        engine.slept = 1000.0
        engine.clock_gap = K.time.time() - K.time.monotonic() - 3600
        K.slept_since_boot = lambda: 1000.0 + 3600
        engine.check_for_a_break()
        age = K.time.monotonic() - engine.last_at
        check("both signs at once: noticed, and the last pulse aged once",
              engine.woke_up is True and 3590 < age < 3610,
              (engine.woke_up, age))

        # The drift catching a sleep while Windows is quiet, and Windows then
        # answering with that same sleep: one wake-up, not two. A second one
        # would start another minute of repeats for nothing.
        engine.woke_up = False
        engine.last_at = K.time.monotonic()
        engine.slept = 1000.0
        engine.clock_gap = K.time.time() - K.time.monotonic() - 3600
        K.slept_since_boot = lambda: None
        engine.check_for_a_break()
        noticed = engine.woke_up
        engine.woke_up = False
        K.slept_since_boot = lambda: 1000.0 + 3600
        engine.check_for_a_break()
        check("a sleep the drift caught is not reported again when Windows "
              "answers", noticed is True and engine.woke_up is False,
              (noticed, engine.woke_up))

        # The real thing, unmocked: a figure in seconds no longer than the
        # machine has been up, sleep included - which is GetTickCount64(), not
        # time.monotonic(): where monotonic stops in a sleep, a weekend asleep
        # is longer than it. Nor negative - except by one tick: GetTickCount64()
        # moves in steps of ~16 ms, so on a machine that has not slept since
        # boot the figure reads up to 16 ms below zero.
        K.slept_since_boot = saved_slept
        live = K.slept_since_boot()
        up = K._kernel32.GetTickCount64() / 1000
        check("the real sleep counter is a sane number of seconds",
              live is None or -0.05 <= live <= up + 1, (live, up))
    finally:
        (engine.woke_up, engine.clock_gap, engine.last_at,
         engine.paused_until, engine.slept) = saved
        K.slept_since_boot = saved_slept


def test_windows_will_not_say_how_long_it_slept():
    """slept_since_boot() when Windows refuses to answer.

    It runs on every turn of the engine loop, so a refusal said every time
    would put a line into the log every second. Said once - and said again if
    it comes back after Windows has answered in between.

    And the engine is built at import time, before the tests redirect the log:
    asking Windows there would write a refusal into the user's real log.
    """
    print("Windows not saying how long the machine slept")

    class Kernel:
        """Stands in for kernel32: 5 s up, none of it asleep."""
        answers = False

        def QueryUnbiasedInterruptTime(self, out):
            out._obj.value = 5 * 10 ** 7        # 100 ns units
            return self.answers

        def GetTickCount64(self):
            return 5000                         # ms

    saved = (K._kernel32, K._no_sleep_counter, K.slept_since_boot)
    saved_log = K.CFG.get("log", True)
    kernel = Kernel()
    try:
        K._kernel32 = kernel
        K._no_sleep_counter = False
        K.CFG["log"] = True             # goes to the redirected file, not the app's
        K.LOG_PATH.write_text("", encoding="utf-8")

        first = K.slept_since_boot()
        K.slept_since_boot()
        said = K.LOG_PATH.read_text(encoding="utf-8").count("will not say")
        check("a refusal gives no figure", first is None, first)
        check("and is said once, not on every turn", said == 1, said)

        kernel.answers = True
        figure = K.slept_since_boot()
        check("an answer gives the figure in seconds", figure == 0.0, figure)
        kernel.answers = False
        K.slept_since_boot()
        said = K.LOG_PATH.read_text(encoding="utf-8").count("will not say")
        check("and a refusal after it is said again", said == 2, said)

        asked = []
        K.slept_since_boot = lambda: asked.append(1)
        K.Engine()
        check("building the engine asks Windows nothing (it happens on import)",
              not asked, len(asked))
    finally:
        K._kernel32, K._no_sleep_counter, K.slept_since_boot = saved
        K.CFG["log"] = saved_log


def test_a_pause_runs_in_real_time():
    """"Pause for 15 minutes" has to mean fifteen minutes of REAL time.

    The deadline used to be kept on the monotonic clock, which on some
    machines stands still while they sleep - so a pause set in the evening
    came back from an overnight standby with its full fifteen minutes still to
    run. It is on the wall clock now, which runs through a sleep whatever the
    machine does, needs no correcting afterwards and cannot be overwritten by
    the engine thread and the window thread in turn.

    Reading the deadline back against the wall clock is what proves which
    clock it is on: the two are billions of seconds apart, so a mismatch
    cannot pass unnoticed.
    """
    print("a pause in real time")
    engine = K.ENGINE
    saved_pause, saved_log = engine.paused_until, K.log
    try:
        K.log = lambda *a, **kw: None        # keeps the test out of the log
        engine.pause(15)
        check("a pause is measured on the clock that keeps running",
              890 < engine.paused() <= 900, engine.paused())
        check("and its deadline is wall-clock time, not time since boot",
              abs(engine.paused_until - K.time.time() - 900) < 2,
              engine.paused_until - K.time.time())
        engine.pause(0)
        check("cancelling it clears the deadline", engine.paused() == 0,
              engine.paused())
    finally:
        engine.paused_until, K.log = saved_pause, saved_log


def test_the_engine_loop_does_its_job():
    """The loop itself, not the sums it uses. Two things it has to do:

    1. Pulse the moment a wake-up is noticed, without waiting for the
       countdown. Everything else about waking up is checked one function at a
       time above - check_for_a_break() sets a flag, gap() divides - and all
       of it would still pass with the flag never wired to a pulse at all.

    2. Survive an unexpected error instead of ending the thread. That failure
       is the silent kind: with the engine gone, error_items stays empty, so
       state() answers "ok", the icon stays green and the window promises the
       speakers are being kept awake while nothing is sent ever again.

    The loop is run in THIS thread, one turn at a time - each stand-in stops
    it, so run() returns instead of looping for the length of the test.
    """
    print("the engine loop does what the pieces cannot")
    engine = K.ENGINE
    saved = (engine.woke_up, engine.last_at, engine.retries,
             list(engine.error_items), engine.paused_until, engine.pulse_now)
    saved_watch = (engine.follow_up, engine.seen, engine.muted,
                   engine.scanned_at, engine.was_off)
    saved_send, saved_check, saved_log = (engine.send, engine.check_for_a_break,
                                          K.log)
    saved_cfg = dict(K.CFG)
    written = []
    try:
        K.log = written.append
        K.CFG["active"] = True
        K.CFG["interval_s"] = 3600      # nothing is due for an hour
        engine.paused_until = 0.0
        engine.pulse_now = False
        engine.last_at = K.time.monotonic()
        engine.error_items, engine.retries = [], 0

        sent = []

        def one_turn_then_stop(reason=""):
            sent.append(reason)

        # The loop is stopped from check_for_a_break(), which runs first every
        # turn - NOT from the stand-in send(). Hanging the exit on send() being
        # called means that when the pulse is the thing that broke, this test
        # HANGS instead of failing, and a hung test looks slow rather than red.
        def one_turn_only():
            saved_check()
            engine.stop.set()
            engine.wake.set()

        engine.check_for_a_break = one_turn_only
        engine.send = one_turn_then_stop
        engine.woke_up = True
        engine.stop.clear()
        engine.run()
        engine.check_for_a_break = saved_check
        check("a wake-up pulses without waiting out the interval",
              sent == [" (after a break)"], sent)

        # and the flag has to be put down again, or it would pulse every
        # second from then on
        check("and the wake-up is not left standing", engine.woke_up is False,
              engine.woke_up)

        # --- the pulse that backs up a cold one ---------------------------
        # Driven through run(), never by setting follow_up by hand: gap() can
        # divide perfectly and the loop still never owe a second pulse at all,
        # and every check that only reads the flag would pass.
        #
        # The case it exists for: the first pulse after a cold start logged as
        # a success, with the speakers sleeping through it.

        def pulses(reason=""):
            sent.append(reason)
            engine.last_at = K.time.monotonic()     # like the real send()

        engine.send = pulses
        engine.check_for_a_break = one_turn_only
        K.CFG["interval_s"] = 3600
        # Set on purpose, not taken from the user's own settings file: with the
        # switch off every check below would pass for the wrong reason. The
        # project has been caught by exactly this three times (CFG["log"],
        # CFG["active"] twice).
        K.CFG["repeat_after_wake"] = True
        engine.woke_up = False
        engine.follow_up = 0
        engine.error_items, engine.retries = [], 0
        engine.last_at = 0.0            # nothing sent yet - the app just started
        sent.clear()
        engine.stop.clear()
        engine.run()
        check("the first pulse after a start goes out at once", sent == [""],
              sent)
        check("and it leaves a whole minute of them owed",
              engine.follow_up == engine.FOLLOW_UPS, engine.follow_up)
        check("due within seconds, not at the end of the interval",
              0 < engine.due_in() <= engine.FOLLOW_UP_S, engine.due_in())

        # Every one of them has to go out, and the log has to say what they
        # are: pulses a quarter of a minute apart otherwise read like a fault.
        #
        # COUNTED, not assumed. There is a count at all because a wake-up
        # pulse and one follow-up were both logged as successes
        # and the speakers still slept through both, because sixteen seconds of
        # cover is not enough for an audio path that is still starting up. A
        # check that only asks "did a second one go?" passes just as happily
        # over the version that stops after that second one.
        engine.scanned_at = K.time.monotonic()      # keep the device scan out
        backing = 0
        for _ in range(engine.FOLLOW_UPS + 3):      # deliberately a few extra
            engine.last_at -= engine.FOLLOW_UP_S + 1
            sent.clear()
            engine.stop.clear()
            engine.run()
            if not sent:
                break
            backing += 1
            check("each backing pulse says what it is",
                  sent == [" (again, the first one may not have been heard)"],
                  sent)
        check("a cold pulse is backed up for the whole minute",
              backing == engine.FOLLOW_UPS, backing)
        check("and then nothing more is owed", engine.follow_up == 0,
              engine.follow_up)

        # Which is the whole of it: owing one for ever would pulse every
        # fifteen seconds until the app was closed.
        engine.last_at -= engine.FOLLOW_UP_S + 1
        sent.clear()
        engine.stop.clear()
        engine.run()
        check("then it goes back to the interval the user chose", sent == [],
              sent)

        # Late is not asleep. A pause that has ended, the app switched back on
        # or the interval shortened all leave the pulse long overdue with the
        # machine running the whole time - nothing below the app restarted, so
        # a minute of backing pulses there would have nothing to catch.
        engine.woke_up = False
        engine.follow_up = 0
        engine.last_at = K.time.monotonic() - 2 * 3600    # two intervals late
        sent.clear()
        engine.stop.clear()
        engine.run()
        check("a pulse that is only late goes out", len(sent) == 1, sent)
        check("but owes nothing behind it - the machine never slept",
              engine.follow_up == 0, engine.follow_up)
        # ... while a real sleep, told by the clock jump, still does. Both
        # sides, or the check above would pass over a loop that never backs
        # anything up again.
        engine.woke_up = True
        engine.follow_up = 0
        sent.clear()
        engine.stop.clear()
        engine.run()
        check("a pulse after a real sleep still owes the whole minute",
              sent == [" (after a break)"]
              and engine.follow_up == engine.FOLLOW_UPS,
              (sent, engine.follow_up))
        engine.follow_up = 0

        # Started with the app switched off and switched on later: nothing has
        # been sent yet, like a fresh start - but the machine ran all along, so
        # there is no audio path coming up for a minute of pulses to catch.
        engine.woke_up = False
        engine.last_at = 0.0
        K.CFG["active"] = False
        sent.clear()
        engine.stop.clear()
        engine.run()                    # one turn while switched off
        K.CFG["active"] = True
        engine.stop.clear()
        engine.run()
        check("switched on long after the start, the first pulse owes nothing",
              sent == [""] and engine.follow_up == 0, (sent, engine.follow_up))
        engine.follow_up = 0
        engine.was_off = False          # the cases below are fresh starts

        # A pulse that THROWS must not take the minute down with it. send()
        # re-reads the device list first, and straight after a wake-up is when
        # that fails - while woke_up is already down, so no later turn is cold
        # enough to owe the minute again.
        def throws(reason=""):
            raise RuntimeError("the device list is not back yet")

        engine.send = throws
        engine.woke_up = True
        engine.follow_up = 0
        engine.stop.clear()
        engine.run()                    # trouble() catches it
        check("a wake-up pulse that throws still leaves the minute owed",
              engine.follow_up == engine.FOLLOW_UPS, engine.follow_up)

        # And when it KEEPS throwing, the minute is not burnt in seconds. After
        # a sleep the last pulse is long in the past; a throw that left that
        # time standing made every following second overdue again, and each of
        # those tries paid one backing pulse off - four failures and the minute
        # was gone before the speakers could have been reached.
        attempts = []

        def keeps_throwing(reason=""):
            attempts.append(reason)
            raise RuntimeError("the device list is not back yet")

        engine.send = keeps_throwing
        engine.woke_up = True
        engine.follow_up = 0
        engine.error_items, engine.retries = [], 0
        engine.last_at = K.time.monotonic() - 2 * 3600     # asleep for hours
        for _ in range(engine.FOLLOW_UPS + 2):             # seconds, not minutes
            engine.stop.clear()
            engine.run()
        check("a pulse that keeps throwing is not retried every second",
              len(attempts) == 1, attempts)
        check("so the minute of backing pulses is still owed",
              engine.follow_up == engine.FOLLOW_UPS, engine.follow_up)
        engine.send = pulses
        engine.follow_up = 0
        engine.error_items, engine.retries = [], 0

        # --- and the switch that turns the whole of it off -----------------
        K.CFG["repeat_after_wake"] = False
        engine.woke_up = False
        engine.follow_up = 0
        engine.error_items, engine.retries = [], 0
        engine.last_at = 0.0
        sent.clear()
        engine.stop.clear()
        engine.run()
        check("switched off, the cold pulse itself still goes out",
              sent == [""], sent)
        check("but nothing is owed behind it", engine.follow_up == 0,
              engine.follow_up)
        engine.last_at -= engine.FOLLOW_UP_S + 1
        sent.clear()
        engine.stop.clear()
        engine.run()
        check("and no backing pulse follows", sent == [], sent)

        # Switched off while pulses are still owed, what is owed runs out. The
        # switch is read only where a debt is SET (follow_ups()), never where
        # one is paid - so that "when is the next pulse" keeps one answer.
        K.CFG["repeat_after_wake"] = True
        engine.woke_up = False
        engine.follow_up = 0
        engine.last_at = 0.0
        sent.clear()
        engine.stop.clear()
        engine.run()                                # cold: the minute is owed
        K.CFG["repeat_after_wake"] = False
        backing = 0
        for _ in range(engine.FOLLOW_UPS + 3):
            engine.last_at -= engine.FOLLOW_UP_S + 1
            sent.clear()
            engine.stop.clear()
            engine.run()
            if not sent:
                break
            backing += 1
        check("switched off mid-way, the pulses already owed still go out",
              backing == engine.FOLLOW_UPS, backing)

        # And a cold pulse with the switch off does not wipe a debt that is
        # still running: max() with what is owed, not a fresh count of nothing.
        engine.follow_up = 2
        engine.woke_up = True
        sent.clear()
        engine.stop.clear()
        engine.run()
        check("nor does a cold pulse with the switch off cancel what is owed",
              engine.follow_up == 2, engine.follow_up)
        engine.follow_up = 0
        K.CFG["repeat_after_wake"] = True
        engine.check_for_a_break = saved_check

        engine.send = saved_send

        def explode():
            engine.stop.set()           # one turn is enough
            engine.wake.set()
            raise RuntimeError("the device list exploded")

        engine.check_for_a_break = explode
        engine.error_items = []
        before = engine.last_at
        engine.stop.clear()
        engine.run()                    # must RETURN, not raise
        # Only a pulse that threw is timed as a failed pulse. An error anywhere
        # else - a device scan that keeps failing every ten seconds - would
        # otherwise keep pushing the real pulse away for as long as it lasts.
        check("an error outside a pulse does not move the pulse's time",
              engine.last_at == before, (before, engine.last_at))
        check("an unexpected error does not end the engine in silence",
              engine.state() == "error", engine.state())
        check("and it says what actually happened",
              "exploded" in (engine.error_text() or ""), engine.error_text())
        check("and the log has it in English",
              any("exploded" in line for line in written), str(written[-1:]))

        # The same fault comes back every second. Reporting it every second
        # would bury the log - roughly 43 000 lines a day - and rotation would
        # then throw away the history that explains it.
        written.clear()
        engine.stop.clear()
        engine.run()
        check("but the same error is not written to the log again",
              written == [], str(written))
    finally:
        engine.send, engine.check_for_a_break, K.log = (saved_send, saved_check,
                                                        saved_log)
        (engine.woke_up, engine.last_at, engine.retries, engine.error_items,
         engine.paused_until, engine.pulse_now) = saved
        (engine.follow_up, engine.seen, engine.muted,
         engine.scanned_at, engine.was_off) = saved_watch
        engine.stop.clear()
        engine.wake.clear()
        K.CFG.clear()
        K.CFG.update(saved_cfg)


def test_a_speaker_plugged_in_gets_the_pulse_at_once():
    """A speaker that becomes reachable has to be pulsed, not made to wait.

    Two ways that happens, and the same problem behind both: a machine that has
    been running for a while and only now gets its speakers connected used to
    send nothing for up to a whole interval, with the speakers asleep for all
    of it - and a speaker that is muted takes the pulse and plays nothing, so
    un-muting leaves it asleep in exactly the same way.

    The device list and the mute state are both stood in for, so this never
    touches the real outputs - and the last part runs the LOOP, because a scan
    that nothing calls would pass every check made by hand and still never fire
    in the app.
    """
    print("a speaker plugged in - or un-muted - gets the pulse at once")
    engine = K.ENGINE
    saved = (engine.seen, engine.muted, engine.scanned_at, engine.last_at,
             engine.woke_up, engine.pulse_now, engine.paused_until,
             engine.retries, list(engine.error_items))
    saved_follow = engine.follow_up
    saved_send, saved_refresh = engine.send, K.refresh_devices
    saved_targets, saved_cfg = K.targets, dict(K.CFG)
    saved_muted = K.endpoint_state
    here = []                       # what the stand-in currently "sees"
    silent = []                     # ... which of those are silenced
    unsure = []                     # ... and which would not answer at all

    def fake_targets(devices=None):
        return [{"name": name, "index": 0, "samplerate": 48000, "channels": 2}
                for name in here], []

    def fake_muted():
        # None is Core Audio refusing to answer, which is NOT "nothing muted".
        # Otherwise (what is silenced, what would not say, how loud each one
        # is) - three answers per device for the mute alone, and the third one
        # is the whole reason the first two are separate sets.
        if silent is None:
            return None
        return ({K._key(n) for n in silent}, {K._key(n) for n in unsure},
                {K._key(n): 1.0 for n in here if n not in unsure})

    speakers = "Speakers (4 - USB Advanced Audio Device)"
    headphones = "Headphones (OMNI USB+)"
    monitor = "2 - MON27X (AMD High Definition Audio Device)"
    try:
        K.refresh_devices = lambda: True
        K.targets = fake_targets
        K.endpoint_state = fake_muted
        K.CFG["active"] = True
        K.CFG["interval_s"] = 3600          # nothing is due for an hour
        engine.paused_until = 0.0
        engine.pulse_now = False
        engine.woke_up = False
        engine.error_items, engine.retries = [], 0
        engine.last_at = K.time.monotonic()
        engine.seen, engine.muted, engine.scanned_at = None, None, 0.0

        here[:] = [headphones]
        check("the first look only takes note, it never pulses",
              engine.a_device_needs_a_pulse() is None, engine.seen)

        engine.scanned_at = 0.0             # let it look again
        check("nothing new means no pulse",
              engine.a_device_needs_a_pulse() is None, engine.seen)

        here[:] = [headphones, speakers]
        check("a scan too soon is skipped, whatever changed",
              engine.a_device_needs_a_pulse() is None, engine.scanned_at)

        engine.scanned_at = 0.0
        check("a speaker that turned up asks for a pulse",
              engine.a_device_needs_a_pulse() == (" (a new device to keep awake)", True),
              engine.seen)

        engine.scanned_at = 0.0
        here[:] = [headphones]
        check("one going away does NOT pulse - it cannot be reached anyway",
              engine.a_device_needs_a_pulse() is None, engine.seen)

        # --- the same thing, done with the mute switch --------------------
        engine.scanned_at = 0.0
        here[:] = [headphones, speakers]
        silent = [speakers]
        check("arriving muted still counts as arriving",
              engine.a_device_needs_a_pulse() == (" (a new device to keep awake)", True),
              engine.seen)

        engine.scanned_at = 0.0
        check("a device that stays muted does not pulse over and over",
              engine.a_device_needs_a_pulse() is None, sorted(engine.muted))

        engine.scanned_at = 0.0
        silent = []
        check("un-muting one asks for a pulse",
              engine.a_device_needs_a_pulse() == (" (a device is audible again)", False),
              sorted(engine.muted))

        engine.scanned_at = 0.0
        check("and only once - the watch was brought up to date",
              engine.a_device_needs_a_pulse() is None, sorted(engine.muted))

        engine.scanned_at = 0.0
        silent = [speakers]
        check("muting one is not a reason to pulse either",
              engine.a_device_needs_a_pulse() is None, sorted(engine.muted))

        # A muted device that goes AWAY drops out of the muted set as surely as
        # one that gets un-muted - the set only ever holds devices that are
        # present. Reading that as "it became audible" pulses at a speaker that
        # has just been unplugged, and writes a log line saying it is audible
        # again while send() reports it missing in the same breath.
        #
        # The check above this one cannot catch that: nothing is muted there,
        # so there is nothing to drop out. It has to be muted first.
        engine.scanned_at = 0.0
        here[:] = [headphones]
        check("a muted device being unplugged is NOT it becoming audible",
              engine.a_device_needs_a_pulse() is None, sorted(engine.muted or ()))
        here[:] = [headphones, speakers]
        silent = [speakers]
        engine.scanned_at = 0.0
        engine.a_device_needs_a_pulse()      # back to: both here, one muted

        # The trap: both things happening in the SAME scan - something arrives
        # while something else is un-muted. Only one pulse goes out, so the
        # answer that did NOT fire must still leave its watch up to date, or
        # the next scan finds the un-mute still pending and sends a second one.
        #
        # It has to be two different devices. One device arriving un-muted
        # cannot show this: a device that is not in the list cannot be in the
        # muted set either (the set is intersected with what is present), so
        # there is nothing stale left behind to fire later. A check built that
        # way passes whether the code updates the watch or not.
        engine.scanned_at = 0.0
        here[:] = [headphones, speakers]
        silent = [speakers]
        engine.a_device_needs_a_pulse()      # known: speakers here and muted
        engine.scanned_at = 0.0
        here[:] = [headphones, speakers, monitor]
        silent = []                          # monitor arrives, speakers wake up
        check("arrival wins when both happen at once",
              engine.a_device_needs_a_pulse() == (" (a new device to keep awake)", True),
              engine.seen)
        engine.scanned_at = 0.0
        check("and the un-mute does NOT fire a second pulse afterwards",
              engine.a_device_needs_a_pulse() is None, sorted(engine.muted))
        here[:] = [headphones, speakers]

        # Someone else's speakers being muted is none of our business: only
        # devices the user picked are compared, so the sets stay small and a
        # mute on an untouched output cannot pulse anything.
        engine.scanned_at = 0.0
        silent = ["Monitor (AMD High Definition Audio Device)"]
        check("a device we do not keep awake is ignored, muted or not",
              engine.a_device_needs_a_pulse() is None, sorted(engine.muted))

        # Core Audio not answering must not look like "nothing is muted".
        engine.scanned_at = 0.0
        silent = [speakers]
        engine.a_device_needs_a_pulse()      # the speakers are known muted now
        engine.scanned_at = 0.0
        silent = None                        # ... and now the read fails
        check("a failed read does not pulse",
              engine.a_device_needs_a_pulse() is None, engine.muted)
        check("and it KEEPS what was known instead of emptying the watch",
              engine.muted == {K._key(speakers)}, engine.muted)
        engine.scanned_at = 0.0
        silent = [speakers]                  # working again, still muted
        check("the look after it does not pulse either, nothing changed",
              engine.a_device_needs_a_pulse() is None, sorted(engine.muted))
        engine.scanned_at = 0.0
        silent = []
        check("proved: un-muting after that failure does pulse",
              engine.a_device_needs_a_pulse() == (" (a device is audible again)", False),
              sorted(engine.muted))

        # The point of keeping the watch: an un-mute that happens WHILE the
        # reading is broken still has to be noticed once it works again.
        # Emptying the watch would make the next good look "fill it in" and
        # the pulse would never come.
        engine.scanned_at = 0.0
        silent = [speakers]
        engine.a_device_needs_a_pulse()      # muted and known to be
        engine.scanned_at = 0.0
        silent = None                        # reading breaks...
        engine.a_device_needs_a_pulse()
        engine.scanned_at = 0.0
        silent = []                          # ...and it was un-muted meanwhile
        check("an un-mute during a broken reading is caught afterwards",
              engine.a_device_needs_a_pulse() == (" (a device is audible again)", False),
              sorted(engine.muted))

        # One endpoint refusing to answer is NOT the same as it being muted.
        # Counting it as muted meant it dropped out again on the next good
        # reading and looked like an un-mute - a pulse, and a log line, about
        # a device nobody had touched.
        engine.scanned_at = 0.0
        silent, unsure = [], []
        engine.a_device_needs_a_pulse()      # both here, neither muted
        engine.scanned_at = 0.0
        unsure = [speakers]                  # the speakers will not answer
        check("an endpoint that will not answer is not a reason to pulse",
              engine.a_device_needs_a_pulse() is None, sorted(engine.muted))
        engine.scanned_at = 0.0
        unsure = []                          # and now it answers again
        check("and recovering from that is not an un-mute either",
              engine.a_device_needs_a_pulse() is None, sorted(engine.muted))

        # The other direction: a device that WAS muted and then would not
        # answer keeps its muted state, so the real un-mute still counts.
        engine.scanned_at = 0.0
        silent = [speakers]
        engine.a_device_needs_a_pulse()
        engine.scanned_at = 0.0
        silent, unsure = [], [speakers]      # muted, then goes quiet on us
        check("a muted device that stops answering stays muted in the watch",
              engine.a_device_needs_a_pulse() is None
              and engine.muted == {K._key(speakers)}, sorted(engine.muted))
        engine.scanned_at = 0.0
        unsure = []                          # answers again, and is audible
        check("so the real un-mute after it is still caught",
              engine.a_device_needs_a_pulse() == (" (a device is audible again)", False),
              sorted(engine.muted))

        # Wired in, part one: the loop has to send it. Everything above would
        # still pass with a_device_needs_a_pulse() called from nowhere at all.
        engine.scanned_at = 0.0
        engine.seen, engine.muted = {K._key(headphones)}, set()
        here[:] = [headphones, speakers]
        sent = []

        def one_turn_then_stop(reason=""):
            sent.append(reason)

        # The loop is stopped from check_for_a_break(), which every turn runs
        # first, NOT from the stand-in send(). Hanging the exit on send() being
        # called is how this test HANGS instead of failing when the pulse is
        # the thing that broke - which is exactly the case it exists to catch.
        saved_check_break = engine.check_for_a_break

        def one_turn_only():
            saved_check_break()
            engine.stop.set()
            engine.wake.set()

        engine.check_for_a_break = one_turn_only
        engine.send = one_turn_then_stop
        # Set, not inherited from the user's settings: with the switch off the
        # follow-up checks below would pass without proving anything.
        K.CFG["repeat_after_wake"] = True
        engine.follow_up = 0
        engine.stop.clear()
        engine.run()
        engine.check_for_a_break = saved_check_break
        check("and the loop is the one that sends it",
              sent == [" (a new device to keep awake)"], sent)
        # A speaker just plugged in brings its audio path up with it, so that
        # first pulse is as likely to be swallowed as the one after a boot -
        # and gets the same backing minute.
        check("a speaker that just turned up is backed up too",
              engine.follow_up == engine.FOLLOW_UPS, engine.follow_up)

        # The same wiring for the other reason: nothing arrives, a device is
        # merely un-muted, and the loop still has to be the one that sends it.
        engine.scanned_at = 0.0
        engine.seen = {K._key(headphones), K._key(speakers)}
        engine.muted = {K._key(speakers)}
        silent = []
        sent.clear()
        engine.check_for_a_break = one_turn_only
        engine.send = one_turn_then_stop
        engine.follow_up = 0
        engine.last_at = K.time.monotonic()
        engine.stop.clear()
        engine.run()
        engine.check_for_a_break = saved_check_break
        check("and the loop sends the un-mute pulse too",
              sent == [" (a device is audible again)"], sent)
        # But an un-mute is NOT a cold start: the device was there all along
        # and Windows was only refusing to let the sound out. Owing a second
        # pulse for it would double every un-mute for nothing.
        check("an un-mute is not cold, so it owes no second pulse",
              engine.follow_up == 0, engine.follow_up)

        # And it must not cancel one that is still owed to an earlier pulse -
        # that debt belongs to a different moment and a different device.
        engine.scanned_at = 0.0
        engine.seen = {K._key(headphones), K._key(speakers)}
        engine.muted = {K._key(speakers)}
        silent = []
        sent.clear()
        engine.check_for_a_break = one_turn_only
        engine.send = one_turn_then_stop
        # Part way through a run of them on purpose, not at the full count: a
        # version that reset the debt to FOLLOW_UPS on every un-mute would pass
        # a check that only asked "is anything still owed?", and would then go
        # on backing up a pulse that never happened.
        engine.follow_up = 2
        engine.last_at = K.time.monotonic()
        engine.stop.clear()
        engine.run()
        engine.check_for_a_break = saved_check_break
        check("nor does it cancel pulses already owed, or add to them",
              sent == [" (a device is audible again)"]
              and engine.follow_up == 2, f"{sent} {engine.follow_up}")

        # Wired in, part two: the REAL send() re-reads the list itself, so it
        # has to leave BOTH watches up to date. Otherwise a device that arrived
        # - or was un-muted - between two scans and got this very pulse still
        # looks new at the next scan and earns a second one.
        engine.send = saved_send
        saved_play, played = K.play, []
        def remembers(device, wave):
            played.append(device["name"])
            return FAKE_TIMING
        K.play = remembers
        try:
            engine.seen = {K._key(headphones)}
            engine.muted = {K._key(speakers)}
            engine.scanned_at = 0.0
            here[:] = [headphones, speakers]
            silent = []
            engine.stop.clear()         # the loop above ended by setting it
            engine.send(" (test)")
            check("a real pulse reached both stand-in devices",
                  played == [headphones, speakers], played)
            after = set(engine.seen or ())
            check("and the watch knows about them already, so no second pulse",
                  after == {K._key(headphones), K._key(speakers)}, sorted(after))
            check("and the mute watch was brought up to date as well",
                  engine.muted == set(), engine.muted)
            engine.scanned_at = 0.0
            check("proved: the very next scan finds nothing new",
                  engine.a_device_needs_a_pulse() is None, engine.seen)
        finally:
            K.play = saved_play
        engine.error_items, engine.retries = [], 0

        # Switched off or paused: what was plugged in meanwhile is not news
        # worth a pulse the second it comes back.
        engine.stop.clear()
        K.CFG["active"] = False
        engine.send = one_turn_then_stop
        sent.clear()

        def stop_after_one():
            engine.stop.set()
            engine.wake.set()

        saved_check_break = engine.check_for_a_break
        engine.check_for_a_break = stop_after_one
        engine.run()
        engine.check_for_a_break = saved_check_break
        check("switched off, the loop sends nothing", sent == [], sent)
        check("and it forgets the list instead of hoarding it",
              engine.seen is None, engine.seen)
        check("the mute watch is forgotten too, for the same reason",
              engine.muted is None, engine.muted)
    finally:
        engine.send, K.refresh_devices = saved_send, saved_refresh
        K.targets, K.endpoint_state = saved_targets, saved_muted
        (engine.seen, engine.muted, engine.scanned_at, engine.last_at,
         engine.woke_up, engine.pulse_now, engine.paused_until, engine.retries,
         engine.error_items) = saved
        engine.follow_up = saved_follow
        engine.stop.clear()
        engine.wake.clear()
        K.CFG.clear()
        K.CFG.update(saved_cfg)


# ------------------------------------------- the engine, the window, the end

class held_lock:
    """The audio lock held by somebody else, the way a long pulse holds it.

    From a thread of its own: it is a lock the same thread may take twice, so
    holding it here would hold nothing.
    """

    def __enter__(self):
        self.taken, self.let_go = threading.Event(), threading.Event()

        def hold():
            with K.AUDIO_LOCK:
                self.taken.set()
                self.let_go.wait(20)
        self.thread = threading.Thread(target=hold, daemon=True)
        self.thread.start()
        assert self.taken.wait(5), "the lock could not be taken"
        return self

    def __exit__(self, *_):
        self.let_go.set()
        self.thread.join(5)


def test_the_list_is_re_read_only_when_it_changes():
    """Looking for new speakers must not restart the audio library every time.

    Every restart is a risk (one of them ended the whole app), and there used
    to be thousands a day. But the shortcut must not cost a single arrival:
    whatever the two lists disagree about has to be looked at again.
    """
    print("the device list is re-read only when Windows reports a change")
    engine = K.ENGINE
    names = ("seen", "muted", "scanned_at", "layout", "gains", "error_items",
             "retries", "last_at", "last_wall", "count", "partly",
             "playing_span")
    saved = {name: getattr(engine, name) for name in names}
    saved_k = (K.refresh_devices, K.outputs, K.targets, K.endpoint_state,
               K.audio_layout, K.play, K._last_outputs)
    saved_cfg = dict(K.CFG)
    in_windows, in_library, default = ["Desk", "Monitor"], [], ["Desk"]
    in_library[:] = in_windows
    chosen, restarts, answers = ["Desk", "Dock"], [], [True]

    def scan():
        engine.scanned_at = 0.0
        before = len(restarts)
        found = engine.a_device_needs_a_pulse()
        return len(restarts) - before, found

    try:
        K.refresh_devices = lambda: restarts.append(1) or True
        K.outputs = lambda: [{"name": name, "index": i, "samplerate": 48000,
                              "channels": 2}
                             for i, name in enumerate(in_library)]
        K.targets = lambda devices=None: (
            [d for d in K.outputs() if d["name"] in chosen], [])
        K.endpoint_state = lambda: (set(), set(), {})
        K.audio_layout = lambda: (
            (frozenset(K._plain(n) for n in in_windows), K._plain(default[0]))
            if answers[0] else None)
        K.play = lambda device, wave: FAKE_TIMING
        K.CFG["devices"], K.CFG["use_default_device"] = ["Desk"], False
        engine.seen = engine.muted = engine.layout = None

        check("the first look reads it", scan() == (1, None), len(restarts))
        got = [scan() for _ in range(5)]
        check("five more with nothing changed read it no more",
              got == [(0, None)] * 5, got)

        default[0] = "Monitor"
        got = [scan()[0], scan()[0]]
        check("another default output: read once", got == [1, 0], got)
        K.CFG["devices"] = ["Desk", "Dock"]
        got = [scan()[0], scan()[0]]
        check("another choice of speakers: read once", got == [1, 0], got)

        # Windows knows the new one before the library does.
        in_windows.append("Dock")
        got = [scan(), scan()]
        check("an output only one side lists is looked at again each time",
              got == [(1, None), (1, None)], got)
        in_library.append("Dock")
        got = scan()
        check("and is pulsed, cold, as soon as both have it", got[0] == 1
              and got[1] and got[1][1] is True, got)
        got = scan()
        check("after which it is quiet again", got == (0, None), got)

        # The window may open during a pulse and then goes by the last list,
        # so that has to be the engine's own, not the one from the start.
        def for_the_window():
            with held_lock():
                return [d["name"] for d in K.outputs_for_window()[0]]
        got = for_the_window()
        check("a window opened during a pulse knows what the scan found",
              got == ["Desk", "Monitor", "Dock"], got)

        # Away while a pulse goes out, back before the next scan: Windows then
        # reports exactly the outputs it reported at the scan before.
        in_library.remove("Dock")
        engine.send(" (test)")
        got = for_the_window()
        check("and what the pulse itself found", got == ["Desk", "Monitor"],
              got)
        in_library.append("Dock")
        got = scan()
        check("one that was missing from a pulse still counts as arriving",
              got[1] and got[1][1] is True, got)

        answers[0] = None
        got = [scan()[0], scan()[0]]
        check("Windows not answering: read every time, as before",
              got == [1, 1], got)
    finally:
        (K.refresh_devices, K.outputs, K.targets, K.endpoint_state,
         K.audio_layout, K.play, K._last_outputs) = saved_k
        for name, value in saved.items():
            setattr(engine, name, value)
        K.CFG.clear()
        K.CFG.update(saved_cfg)

    # The real two lists. If they never matched on this machine, everything
    # above would be true and the restarts would go on all the same.
    layout = K.audio_layout()
    check("Windows names the outputs whenever Core Audio answers at all",
          layout is not None or K.endpoint_state() is None, layout)
    if layout is not None:
        K.refresh_devices()
        listed = {K._plain(d["name"]) for d in K.outputs()}
        check("here, Windows and the library list the same outputs",
              listed == layout[0], sorted(listed ^ layout[0]))
        index = K.default_output()
        ours = [K._plain(d["name"]) for d in K.outputs()
                if d["index"] == index]
        check("and agree on the default one",
              ours == ([layout[1]] if layout[1] else []), (ours, layout[1]))


def test_windows_not_naming_the_default_output_is_said_once():
    print("Windows not naming the default output is logged, and once")
    saved = (K._default_endpoint, K.endpoint_state, K.log)
    lines, faults = [], ["first fault"]

    def refuses():
        raise OSError(faults[0])
    try:
        K.log, K._default_endpoint = lines.append, refuses
        K.endpoint_state = lambda: (set(), set(), {"desk": 1.0})
        got = [K.audio_layout() for _ in range(3)]
        check("it counts as no answer", got == [None] * 3, got)
        check("the log says so once", len(lines) == 1
              and "first fault" in lines[0], lines)
        faults[0] = "second fault"
        K.audio_layout()
        check("another fault gets a line of its own", len(lines) == 2, lines)
        K._default_endpoint = lambda: "desk"
        check("and an answer is an answer again",
              K.audio_layout() == (frozenset({"desk"}), "desk"))
    finally:
        K._default_endpoint, K.endpoint_state, K.log = saved


def test_the_window_does_not_wait_for_a_pulse():
    print("the window gets a device list even while a pulse holds the outputs")
    saved = (K.outputs, K.default_output, K._last_outputs)
    try:
        K.outputs, K.default_output = lambda: ["first"], lambda: 1
        check("free: the list is read", K.outputs_for_window() == (["first"], 1))
        K.outputs, K.default_output = lambda: ["second"], lambda: 2
        with held_lock():
            started = time.monotonic()
            got = K.outputs_for_window()
            took = time.monotonic() - started
        check("held: the last list, at once", got == (["first"], 1)
              and took < 1.0, (got, round(took, 2)))
        check("free again: the new one",
              K.outputs_for_window() == (["second"], 2))
    finally:
        K.outputs, K.default_output, K._last_outputs = saved


def test_a_pulse_to_several_outputs():
    print("a pulse to several outputs is one piece, and quitting stops it")
    engine = K.ENGINE
    names = ("seen", "muted", "scanned_at", "layout", "gains", "error_items",
             "retries", "last_at", "last_wall", "count", "partly",
             "playing_span")
    saved = {name: getattr(engine, name) for name in names}
    saved_k = (K.refresh_devices, K.targets, K.play, K.log)
    played, got_in, lines, on_play = [], [], [], []

    def stand_in(device, wave):
        # Somebody else asking for the list right now - "Reload the device
        # list" does exactly that - has to be kept out.
        def ask():
            free = K.AUDIO_LOCK.acquire(timeout=0.05)
            got_in.append(free)
            if free:
                K.AUDIO_LOCK.release()
        other = threading.Thread(target=ask)
        other.start()
        other.join()
        played.append(device["name"])
        for action in on_play:
            action()
        return FAKE_TIMING

    try:
        K.refresh_devices = lambda: True
        K.targets = lambda devices=None: (
            [{"name": name, "index": i, "samplerate": 48000, "channels": 2}
             for i, name in enumerate(("One", "Two"))], [])
        K.play, K.log = stand_in, lines.append
        engine.stop.clear()
        engine.send(" (test)")
        check("both played", played == ["One", "Two"], played)
        check("and nobody could re-read the list in between",
              got_in == [False, False], got_in)

        played.clear()
        lines.clear()
        on_play.append(engine.stop.set)
        engine.send(" (test)")
        check("quitting during the first: the second is not started",
              played == ["One"], played)
        check("and the log says what did go out and what was left out",
              len(lines) == 1 and "-> One (" in lines[0]
              and lines[0].endswith("| quitting, not sent to: Two"), lines)

        played.clear()
        lines.clear()
        count = engine.count
        answer = engine.send(" (test)")
        check("quitting before it began: nothing sent, nothing recorded",
              (played, lines, answer, engine.count) == ([], [], None, count),
              (played, lines, answer, engine.count - count))
        K.targets = lambda devices=None: ([], ["Unplugged"])
        answer = engine.send(" (test)")
        check("not even about a chosen speaker that is not connected",
              (lines, answer, engine.count) == ([], None, count),
              (lines, answer))
        engine.stop.clear()
        engine.send(" (test)")
        check("which without quitting is a failed pulse as ever",
              len(lines) == 1 and "Unplugged" in lines[0], lines)
    finally:
        engine.stop.clear()
        K.refresh_devices, K.targets, K.play, K.log = saved_k
        for name, value in saved.items():
            setattr(engine, name, value)


def test_the_end_of_the_session_is_logged():
    """Windows taking the app down must not look like a crash in the log.

    The messages are the real ones, sent to the real hidden window - but only
    to the one belonging to THIS process: the app the user is running has a
    window of the same class, and must not be told that Windows is ending.
    """
    print("signing out and shutting down leave an end in the log")
    check("signing out and shutting down are told apart",
          "signing out" in K.session_end_line(K.ENDSESSION_LOGOFF)
          and "shutting down" in K.session_end_line(0))

    u32 = ctypes.WinDLL("user32")
    u32.FindWindowExW.restype = wintypes.HWND
    u32.FindWindowExW.argtypes = [wintypes.HWND, wintypes.HWND,
                                  wintypes.LPCWSTR, wintypes.LPCWSTR]
    u32.GetWindowThreadProcessId.argtypes = [wintypes.HWND,
                                             ctypes.POINTER(wintypes.DWORD)]
    u32.SendMessageW.restype = ctypes.c_ssize_t
    u32.SendMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM,
                                 wintypes.LPARAM]

    def our_window():
        hwnd = None
        while True:
            hwnd = u32.FindWindowExW(None, hwnd, K.SESSION_WINDOW, None)
            if not hwnd:
                return None
            owner = wintypes.DWORD()
            u32.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
            if owner.value == os.getpid():
                return hwnd

    engine = K.ENGINE
    saved = (K.log, K.stop_crash_trace, K._ended)
    saved_playing = engine.playing_from, engine.playing_span
    saved_arming, saved_cfg = K.start_crash_trace, dict(K.CFG)
    lines, disarmed, armed = [], [], []
    thread = threading.Thread(target=K.watch_session_end, daemon=True)
    try:
        K.log, K._ended = lines.append, False
        engine.playing_from = 0.0
        engine.stop.clear()
        K.stop_crash_trace = lambda: disarmed.append(1)
        K.start_crash_trace = lambda: armed.append(1)
        thread.start()
        until = time.monotonic() + 5
        while not our_window() and time.monotonic() < until:
            time.sleep(0.05)
        hwnd = our_window()
        check("the hidden window is there", bool(hwnd), lines)
        if not hwnd:
            return
        check("it never stands in the way of a shutdown",
              u32.SendMessageW(hwnd, K.WM_QUERYENDSESSION, 0, 0) == 1)
        check("being asked is not an end yet", lines == [], lines)
        u32.SendMessageW(hwnd, K.WM_ENDSESSION, 0, 0)
        check("nor is a shutdown that was called off", lines == [], lines)
        u32.SendMessageW(hwnd, K.WM_ENDSESSION, 1, K.ENDSESSION_CLOSEAPP)
        check("an installer's request is noted, but ends nothing",
              len(lines) == 1 and not lines[0].startswith("Ended")
              and not disarmed and not engine.stop.is_set(), lines)
        engine.note("Pulse of a run that goes on")
        check("a pulse is logged while the run goes on", len(lines) == 2,
              lines)
        lines.clear()
        # As Windows sends it: the top bit makes the number negative.
        u32.SendMessageW(hwnd, K.WM_ENDSESSION, 1,
                         K.ENDSESSION_LOGOFF - (1 << 32))
        check("signing out ends the run in the log",
              lines == [K.session_end_line(K.ENDSESSION_LOGOFF)]
              and disarmed == [1], (lines, disarmed))
        K.say_ended()
        check("and the usual ending does not add a second one",
              len(lines) == 1, lines)
        engine.note("Pulse that ended too late")
        engine.trouble(OSError("the sound system is gone already"))
        check("and nothing of the engine's follows the end",
              len(lines) == 1, lines)

        # The same in the middle of a pulse: its line will not come any more,
        # so the last one says that it was on its way.
        lines.clear()
        K._ended = False
        engine.playing_from, engine.playing_span = time.monotonic(), 2.5
        u32.SendMessageW(hwnd, K.WM_ENDSESSION, 1, 0)
        check("a pulse cut short by the shutdown is part of the last line",
              lines == [K.session_end_line(0) + " A pulse was going out."],
              lines)

        # From here on the loop of an engine that is not the app's, with the
        # clock of the wait turned to where it is needed.
        def turns(other, seconds):
            loop = threading.Thread(target=other.run, daemon=True)
            loop.start()
            time.sleep(seconds)
            other.stop.set()
            other.wake.set()
            loop.join(5)
            return not loop.is_alive()

        def another():
            other = K.Engine()

            def send(reason=""):
                sent.append(reason)
                other.last_at = time.monotonic()
            other.send = send
            other.scanned_at = time.monotonic()     # no scan in between
            return other

        check("the engine is told to hold still",
              getattr(engine, "held_until", 0.0) > time.monotonic() + 60)
        sent = []
        K.CFG["active"], K.CFG["interval_s"] = True, 180
        held = another()
        held.held_until = time.monotonic() + 60
        check("no pulse is started while Windows is ending", turns(held, 1.5)
              and sent == [], sent)

        # Windows lets the app live after all. It must not sit in the tray,
        # green and silent, until somebody happens to restart it.
        lines.clear()
        freed = another()
        freed.held_until = time.monotonic() - 1
        check("the session goes on: so do the pulses", turns(freed, 1.0)
              and sent == [""], sent)
        check("the log says why it does not end after its last line",
              len(lines) == 1 and "carrying on" in lines[0], lines)
        check("and the crash trace is armed again", armed == [1], armed)
        freed.note("Pulse of the run that goes on")
        check("which is written to again", len(lines) == 2, lines)
    finally:
        K.log, K.stop_crash_trace, K._ended = saved
        K.start_crash_trace = saved_arming
        K.CFG.update(saved_cfg)
        engine.held_until = 0.0
        engine.playing_from, engine.playing_span = saved_playing
        engine.error_items, engine.retries, engine.partly = [], 0, False
        engine.stop.clear()
        engine.wake.clear()
        if thread.ident:
            u32.PostThreadMessageW(thread.ident, 0x0012, 0, 0)      # WM_QUIT
            thread.join(5)


def test_the_audio_library_can_come_back():
    """A library that failed to start once must not stay down for good.

    The real library is really stopped here, twice; only its start is made to
    fail. What used to happen: after one failed start every later attempt
    ended on stopping what was not running, and never got to the start.
    """
    print("the audio library is started again after it failed to")
    engine, sd = K.ENGINE, K.sd
    names = ("seen", "muted", "scanned_at", "layout", "gains", "error_items",
             "retries", "last_at", "last_wall", "count", "partly",
             "playing_span", "disagreement", "disagreed")
    saved = {name: getattr(engine, name) for name in names}
    saved_k = (sd._initialize, K.log, K.audio_layout, K.targets,
               K.endpoint_state)
    lines, real_start, real_stop = [], sd._initialize, sd._terminate

    def refuses():
        raise sd.PortAudioError("pretended: not now")
    try:
        K.log = lines.append
        check("the library runs to begin with", sd._initialized == 1,
              sd._initialized)
        sd._initialize = refuses
        got = [K.refresh_devices() for _ in range(3)]
        check("a start that fails is reported", got == [False] * 3, got)
        check("once in the log, not once per attempt", len(lines) == 1
              and "not now" in lines[0], lines)
        remembered = K._last_outputs
        check("the window opens all the same, with the last list",
              K.outputs_for_window() == remembered
              and K.outputs_for_window() == remembered)
        check("which the log says once as well", len(lines) == 2, lines)

        # What the engine makes of it: the pulse fails, and once the library
        # is back the speaker is pulsed as if it had just been plugged in.
        K.audio_layout = lambda: (frozenset({"desk"}), "desk")
        K.endpoint_state = lambda: (set(), set(), {})
        engine.seen, engine.layout = {"desk"}, "settled before it went down"
        failed = None
        try:
            engine.send(" (test)")
        except Exception as error:
            failed = error
        check("a pulse without the library is an error, not a success",
              isinstance(failed, sd.PortAudioError), failed)
        sd._initialize = real_start
        K.targets = lambda devices=None: ([{"name": "Desk", "index": 0}], [])
        engine.scanned_at = 0.0
        try:
            got = engine.a_device_needs_a_pulse()
        except sd.PortAudioError as error:
            got = error
        check("the next scan brings it back", sd._initialized == 1,
              (sd._initialized, got))
        check("and asks for a pulse at once, a cold one",
              isinstance(got, tuple) and got[1] is True, got)
        check("the log says that it runs again",
              any("running again" in line for line in lines), lines)
        check("and the outputs can be read", len(K.outputs()) >= 0)

        # "Reload the list" in the window restarts the library as well. When
        # that goes wrong Windows reports no change, and the engine used to
        # find out at the next pulse only - a whole interval later.
        def scan():
            engine.scanned_at = 0.0
            try:
                return engine.a_device_needs_a_pulse()
            except sd.PortAudioError:
                return "library down"
        real_settled = engine.settled
        engine.settled = lambda layout, listed: True
        got = [scan(), scan()]
        check("all is quiet again", got == [None, None], got)
        sd._initialize = refuses
        K.refresh_devices()
        got = scan()
        check("the library brought down from the window: the scan notices",
              got == "library down", got)
        sd._initialize = real_start
        got = scan()
        check("and pulses, cold, once it is back",
              isinstance(got, tuple) and got[1] is True, got)
        got = [scan(), scan()]
        check("once", got == [None, None], got)

        # It runs and will not be stopped: nobody has been unplugged, so
        # there is nothing to greet - every ten seconds, for good.
        check("the library runs", K.refresh_devices() is True)
        sd._terminate = refuses
        engine.layout = None
        got = [scan() for _ in range(3)]
        check("a library that will not stop is no reason for a pulse",
              got == [None] * 3 and sd._initialized == 1,
              (got, sd._initialized))
    finally:
        (sd._initialize, K.log, K.audio_layout, K.targets,
         K.endpoint_state) = saved_k
        sd._terminate = real_stop
        engine.__dict__.pop("settled", None)
        if not sd._initialized:
            sd._initialize()
        for name, value in saved.items():
            setattr(engine, name, value)


# Imports the app in a process of its own, with a library whose first starts
# fail - the way it fails when Windows is not ready yet.
WITHOUT_SOUND = """
import sys
sys.path.insert(0, sys.argv[1])
failures = int(sys.argv[2])
import _sounddevice
real = _sounddevice.ffi
class Library:
    def __init__(self, lib):
        self.lib = lib
    def __getattr__(self, name):
        if name == "Pa_Initialize":
            return self.start
        return getattr(self.lib, name)
    def start(self):
        global failures
        if failures:
            failures -= 1
            return -9999
        return self.lib.Pa_Initialize()
class Ffi:
    def __getattr__(self, name):
        return getattr(real, name)
    def dlopen(self, *args):
        return Library(real.dlopen(*args))
_sounddevice.ffi = Ffi()
import keep_alive as K
print("imported", K.sd._initialized, K.SOUND_START_ERROR is not None)
print("restarted", K.refresh_devices(), len(K.outputs()) >= 0)

import ctypes
from ctypes import wintypes
class Memory(ctypes.Structure):
    _fields_ = [("size", wintypes.DWORD), ("faults", wintypes.DWORD),
                ("sizes", ctypes.c_size_t * 8), ("private", ctypes.c_size_t)]
memory = Memory(size=ctypes.sizeof(Memory))
k32, psapi = ctypes.WinDLL("kernel32"), ctypes.WinDLL("psapi")
k32.GetCurrentProcess.restype = wintypes.HANDLE
psapi.GetProcessMemoryInfo.argtypes = [
    wintypes.HANDLE, ctypes.POINTER(Memory), wintypes.DWORD]
psapi.GetProcessMemoryInfo(k32.GetCurrentProcess(), ctypes.byref(memory),
                           memory.size)
print("reserved", memory.private // 2**20, "MB")
"""


def test_the_app_starts_without_the_audio_library():
    print("the app starts even when the audio library does not")
    windows = str(Path(K.__file__).resolve().parent)
    # One failure: the import itself. Two: the second attempt as well, so the
    # module comes up with the library down.
    for failures, started in ((0, "imported 1 False"), (1, "imported 1 True"),
                              (2, "imported 0 True")):
        run = subprocess.run(
            [sys.executable, "-c", WITHOUT_SOUND, windows, str(failures)],
            capture_output=True, text=True, timeout=60,
            env=dict(os.environ, DKSA_DATA_DIR=str(TEST_DATA)))
        check(f"{failures} failed start(s): it is imported and then starts",
              run.returncode == 0 and started in run.stdout
              and "restarted True True" in run.stdout,
              (run.returncode, run.stdout, run.stderr[-600:]))
    # numpy takes about 21 MB per thread; on two cores the difference would
    # be too small to tell apart from anything else.
    if (os.cpu_count() or 1) >= 8:
        reserved = int(run.stdout.split("reserved ")[1].split()[0])
        check("and does not reserve memory for threads it never starts",
              reserved < 120, f"{reserved} MB")


def test_lists_that_never_agree():
    """Two lists of outputs that differ for good must not bring the restarts
    back - nor may that be decided about a device still on its way."""
    print("outputs only one side lists: looked at again, but not for ever")
    engine = K.ENGINE
    saved = (engine.disagreement, engine.disagreed, K.log)
    lines, limit = [], engine.DISAGREE_SCANS
    layout = (frozenset({"desk", "ghost"}), "desk", (), True)
    other = (frozenset({"desk", "guest"}), "desk", (), True)
    try:
        K.log = lines.append
        engine.disagreement, engine.disagreed = None, 0
        got = [engine.settled(layout, {"desk"}) for _ in range(limit - 1)]
        check("not taken for lasting yet", got == [False] * (limit - 1)
              and not lines, (got, lines))
        check("another difference starts the count again",
              [engine.settled(other, {"desk"}) for _ in range(limit - 1)]
              == [False] * (limit - 1) and not lines, lines)
        check("the same one long enough is taken as it is",
              engine.settled(other, {"desk"}) is True)
        check("and logged with the names", len(lines) == 1
              and "Only Windows: guest" in lines[0]
              and "Only the library: nothing" in lines[0], lines)
        check("once", engine.settled(other, {"desk"}) is True
              and len(lines) == 1, lines)
        check("the same outputs are settled at the first look",
              engine.settled(layout, {"desk", "ghost"}) is True)
        check("and what was counted is forgotten",
              engine.settled(other, {"desk"}) is False)
    finally:
        engine.disagreement, engine.disagreed, K.log = saved


def test_quitting_by_hand_is_told_from_a_crash():
    """Task Scheduler starts the app every few minutes in case it has died.
    It must leave alone an app that runs, and one the user has closed."""
    print("a scheduled start leaves a closed app closed")
    saved = (startup.signed_in_at, startup.app_is_running, K.log)
    lines, signed_in = [], [startup.signed_in_at()]
    marker = startup.quit_marker(K.DATA)
    try:
        check("Windows says when the user signed in, and it was in the past",
              signed_in[0] is not None and signed_in[0] / 1e7 - 11644473600
              < time.time(), signed_in[0])
        K.log = lines.append
        startup.app_is_running = lambda: False
        startup.signed_in_at = lambda: signed_in[0]
        marker.unlink(missing_ok=True)
        check("nothing runs and nobody closed it: there is work to do",
              startup.nothing_to_do(K.DATA) is False)
        K.quit_by_user("Quit by the user.")
        check("closed by hand: nothing to do",
              startup.nothing_to_do(K.DATA) is True)
        check("the log has the user's line and no complaint",
              lines == ["Quit by the user."], lines)
        signed_in[0] += 1
        check("after the next sign-in there is again",
              startup.nothing_to_do(K.DATA) is False)
        signed_in[0] = None
        check("nor is it left down when Windows will not tell the time",
              startup.nothing_to_do(K.DATA) is False)
        lines.clear()
        K.quit_by_user("Quit by the user.")
        check("not even when it would not at the time of quitting",
              startup.nothing_to_do(K.DATA) is False)
        check("which the log announces, or it would look like a fault",
              len(lines) == 2 and "may start the app again" in lines[1],
              lines)
        marker.write_text("nonsense", encoding="utf-8")
        check("a damaged note counts as none",
              startup.nothing_to_do(K.DATA) is False)
        startup.forget_the_quit(K.DATA)
        startup.forget_the_quit(K.DATA)
        check("and it can be thrown away, even twice", not marker.exists())
        startup.app_is_running = lambda: True
        check("a running app: nothing to do",
              startup.nothing_to_do(K.DATA) is True)
    finally:
        startup.signed_in_at, startup.app_is_running, K.log = saved
        marker.unlink(missing_ok=True)

    # The lock, under a name of its own: the real one may belong to the app
    # the user is running.
    saved = startup.MUTEX_NAME, K._mutex, K.log
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateMutexW.restype = wintypes.HANDLE
    k32.CreateMutexW.argtypes = [wintypes.LPCVOID, wintypes.BOOL,
                                 wintypes.LPCWSTR]
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    try:
        startup.MUTEX_NAME = f"DaKeepSpeakersAlive_test_{os.getpid()}"
        K.log = lines.append
        check("nobody holds the lock", not startup.app_is_running())
        other = k32.CreateMutexW(None, False, startup.MUTEX_NAME)
        check("somebody does", startup.app_is_running()
              and K.already_running())
        lines.clear()
        started = time.monotonic()
        check("a copy that is not quitting is not waited for",
              K.wait_for_a_quitting_copy() is False
              and time.monotonic() - started < 1 and not lines, lines)
        startup.remember_the_quit(K.DATA)
        threading.Timer(1.0, k32.CloseHandle, (other,)).start()
        started = time.monotonic()
        waited = K.wait_for_a_quitting_copy()
        took = time.monotonic() - started
        check("one that is quitting is, until it has ended",
              waited is True and 0.8 < took < 5, (waited, round(took, 2)))
        check("the lock now belongs to the new copy",
              startup.app_is_running() and bool(K._mutex))
        check("the log says what it was waiting for", len(lines) == 1
              and "still quitting" in lines[0], lines)
    finally:
        if K._mutex and K._mutex != saved[1]:
            k32.CloseHandle(K._mutex)
        startup.MUTEX_NAME, K._mutex, K.log = saved
        marker.unlink(missing_ok=True)

    installer = (ROOT / "installer" / "installer.py").read_text(
        encoding="utf-8")
    check("the installer looks for the same lock",
          f'MUTEX_NAME = "{startup.MUTEX_NAME}"' in installer)


def test_the_task_brings_a_dead_app_back():
    """The scheduled task, as it would be handed to Windows.

    Where the repetition sits is the point: on the logon trigger it would only
    begin at the next logon, and the task is always created after one.
    """
    print("the scheduled task looks after the app")
    saved = K._quiet
    tasks, verdicts = [], []

    def windows_reads(path):
        """Task Scheduler's own verdict on the file. A definition is only
        filled in from it, in memory - nothing is registered."""
        run = subprocess.run(
            ["powershell", "-NoProfile", "-Command",
             "$ErrorActionPreference='Stop'; "
             "$s = New-Object -ComObject Schedule.Service; $s.Connect(); "
             "$t = $s.NewTask(0); "
             "$t.XmlText = [IO.File]::ReadAllText($env:DKSA_TASK_XML); "
             "$t.Triggers | ForEach-Object { "
             "\"$($_.Type) $($_.Enabled) $($_.Repetition.Interval)\" }"],
            capture_output=True, text=True, timeout=60,
            env=dict(os.environ, DKSA_TASK_XML=path))
        return run.stdout.split("\n"), run.stderr[-300:]

    def scheduler(command):
        path = command.split('/XML "')[1].rstrip('"')
        tasks.append(K.ET.fromstring(
            Path(path).read_text(encoding="utf-16").split("?>", 1)[1]))
        verdicts.append(windows_reads(path))
        return True
    try:
        K._quiet = scheduler
        before = K.datetime.now()
        created = K._create_task()
    finally:
        K._quiet = saved
    ns = "{http://schemas.microsoft.com/windows/2004/02/mit/task}"
    task = tasks[0]

    def text(path):
        found = task.find("/".join(ns + part for part in path.split("/")))
        return None if found is None else found.text
    check("the task was handed over", created is True)
    # 9 = at logon, 1 = at a time
    check("Windows can read it, with both triggers on",
          [line.strip() for line in verdicts[0][0] if line.strip()]
          == ["9 True", f"1 True PT{K.RESTART_CHECK_MIN}M"], verdicts[0])
    check("it repeats every few minutes, on a trigger of its own",
          text("Triggers/TimeTrigger/Repetition/Interval")
          == f"PT{K.RESTART_CHECK_MIN}M"
          and text("Triggers/LogonTrigger/Repetition/Interval") is None)
    check("with no end", text("Triggers/TimeTrigger/Repetition/Duration")
          is None and text("Triggers/TimeTrigger/EndBoundary") is None)
    first = K.datetime.fromisoformat(
        text("Triggers/TimeTrigger/StartBoundary"))
    check("starting a few minutes from now",
          0 < (first - before).total_seconds() < 60 * K.RESTART_CHECK_MIN + 5,
          first)
    check("and it still starts at logon",
          text("Triggers/LogonTrigger/Enabled") == "true")
    check("a second copy is never started next to its own",
          text("Settings/MultipleInstancesPolicy") == "IgnoreNew")
    check("the computer is not woken up for it",
          text("Settings/WakeToRun") == "false")
    arguments = text("Actions/Exec/Arguments")
    check("the app is told who starts it",
          arguments.endswith("--scheduled"), arguments)
    check("and run from the sources, what to run",
          arguments.startswith(f'"{K.HERE / "keep_alive.py"}" '), arguments)


def test_a_superfluous_start_costs_nothing():
    """The whole start, as Task Scheduler does it, while the app is running.

    It must end before the audio and the window are even loaded, leave no
    trace, and never show the "already running" message - twelve an hour.
    """
    print("a scheduled start that is not needed ends at once")
    folder = Path(tempfile.mkdtemp(prefix="dksa-scheduled-"))
    (folder / "sitecustomize.py").write_text(
        "import startup\n"
        "startup.app_is_running = lambda: True\n", encoding="utf-8")
    data = folder / "data"
    data.mkdir()
    windows = Path(K.__file__).resolve().parent
    try:
        started = time.monotonic()
        run = subprocess.run(
            [sys.executable, "-X", "importtime", str(windows / "keep_alive.py"),
             "--scheduled"], capture_output=True, text=True, timeout=60,
            env=dict(os.environ, DKSA_DATA_DIR=str(data),
                     PYTHONPATH=os.pathsep.join([str(folder), str(windows)])))
        took = time.monotonic() - started
        check("it ends by itself, without an error",
              run.returncode == 0, (run.returncode, run.stderr[-400:]))
        check("before anything heavy is loaded", "| numpy" not in run.stderr
              and "sounddevice" not in run.stderr
              and "startup" in run.stderr, f"{took:.1f} s")
        check("and leaves nothing behind", list(data.iterdir()) == [],
              list(data.iterdir()))
    finally:
        shutil.rmtree(folder, ignore_errors=True)


def test_an_app_the_installer_was_not_to_start():
    """"Start the app" unticked at the end of the installation, with "start at
    logon" on: the five-minute check would start it all the same."""
    print("an app the installer was told not to start stays off")
    sys.path.insert(0, str(ROOT / "installer"))
    import installer as I

    class Value:
        def __init__(self, value):
            self.get = lambda: value

    saved = I.subprocess, I.other_instance_running, I.TARGET_DIR
    folder = Path(tempfile.mkdtemp(prefix="dksa-stay-off-"))
    (folder / I.EXE_NAME).write_bytes(b"")
    started, running = [], [False]

    def finish(launch):
        started.clear()
        window = types.SimpleNamespace(
            uninstalling=False, manual=Value(False), launch=Value(launch),
            r=types.SimpleNamespace(destroy=lambda: None))
        I.ResultWindow.finish(window)
        return [command[1:] for command in started]
    try:
        I.subprocess = types.SimpleNamespace(Popen=started.append)
        I.other_instance_running = lambda: running[0]
        I.TARGET_DIR = folder
        got = finish(True)
        check("ticked: it is started", got == [[]], got)
        got = finish(False)
        check("unticked: it is told to stay off", got == [["--stay-off"]], got)
        running[0] = True
        got = finish(False)
        check("unless it runs already", got == [], got)
        running[0] = False
        (folder / I.EXE_NAME).unlink()
        got = finish(False)
        check("or is not there at all", got == [], got)
    finally:
        I.subprocess, I.other_instance_running, I.TARGET_DIR = saved

    # And what the app does when told. Guarded by the time limit: the same
    # command without the switch would stay in the tray.
    data = folder / "data"
    data.mkdir()
    # Should it start after all, then without a sound.
    (data / "config.json").write_text('{"active": false}', encoding="utf-8")
    try:
        run = subprocess.run(
            [sys.executable, str(Path(K.__file__).resolve()), "--stay-off",
             "--no-dialog", "--quit-after", "5"],
            capture_output=True, text=True, timeout=60,
            env=dict(os.environ, DKSA_DATA_DIR=str(data)))
        written = (data / "keep_alive.log").read_text(encoding="utf-8") \
            if (data / "keep_alive.log").exists() else ""
        check("it ends without starting", run.returncode == 0
              and "Start." not in written, (run.returncode, written[-300:]))
        check("says so in the log", "not to start" in written, written[-300:])
        check("and the scheduled starts leave it alone",
              startup.quit_in_this_session(data) is True)
    finally:
        shutil.rmtree(folder, ignore_errors=True)


def test_tests_have_a_data_folder_of_their_own():
    print("the tests keep the app's files out of the source folder")
    check("the data folder is the one the test chose", K.DATA == TEST_DATA,
          K.DATA)
    check("and that is where the import wrote its settings",
          (TEST_DATA / "config.json").exists(), sorted(TEST_DATA.iterdir()))


# --------------------------------------------------- dynamic volume correction

def test_the_volume_correction():
    """The pulse has to arrive at the speaker at the level that was chosen.

    Windows attenuates it like any other sound. Measured on this machine, an
    output with its slider at 4 % came back at -31.7 dB - so a pulse set to
    1 % of full scale left the machine at 0.026 %, which is little enough for
    the speakers to sleep through the very thing meant to wake them.

    Two properties are checked here, and the second one is what makes the
    setting safe to switch on at all:

      - with it on, what ARRIVES equals what was asked for
      - it never sends more than the same setting would at full volume, so a
        pulse the user cannot hear stays one
    """
    print("dynamic volume correction")
    # --- the arithmetic on its own ------------------------------------
    check("full volume changes nothing", K.corrected_amp(1.0, 1.0) == 1.0,
          K.corrected_amp(1.0, 1.0))
    check("half of it through means twice as much out",
          K.corrected_amp(1.0, 0.5) == 2.0, K.corrected_amp(1.0, 0.5))
    # An endpoint that would not answer has NO attenuation, which is not the
    # same as an attenuation of none. Guessing here would raise the pulse on
    # the strength of a number nobody read.
    check("an unknown attenuation leaves the setting alone",
          K.corrected_amp(1.0, None) == 1.0, K.corrected_amp(1.0, None))
    check("and so does a nonsensical one", K.corrected_amp(1.0, 0.0) == 1.0,
          K.corrected_amp(1.0, 0.0))
    check("it never asks for more than full scale",
          K.corrected_amp(1.0, 1e-6) == K.AMP_CEILING,
          K.corrected_amp(1.0, 1e-6))
    # The other direction: a gain above 1 would mean Windows making the pulse
    # louder. It does not - but dividing by such a figure would quietly send
    # LESS than was asked for, which is the failure this setting exists to fix.
    check("and never for less than the setting itself",
          K.corrected_amp(2.0, 1.5) == 2.0, K.corrected_amp(2.0, 1.5))

    # --- what the speaker actually gets --------------------------------
    engine = K.ENGINE
    saved_play, saved_targets = K.play, K.targets
    saved_state, saved_cfg = K.endpoint_state, dict(K.CFG)
    saved_engine = (engine.gains, list(engine.error_items), engine.retries,
                    engine.seen, engine.muted)
    saved_problems = list(K.PROBLEMS)
    quiet_speaker = "Speakers (4 - USB Advanced Audio Device)"
    loud_speaker = "Headphones (OMNI USB+)"
    unknown_speaker = "Monitor (AMD High Definition Audio Device)"
    # 0.025971 is the real reading from this machine's slider at 4 %. Keyed by
    # the full name, the way endpoint_state() hands them over.
    gains = {K._plain(quiet_speaker): 0.025971, K._plain(loud_speaker): 1.0}
    played = []

    def record(device, wave):
        played.append((device["name"], float(np.max(np.abs(wave)))))
        return FAKE_TIMING

    def three_devices(devices=None):
        return [{"name": name, "index": i, "samplerate": 48000, "channels": 2}
                for i, name in enumerate((quiet_speaker, loud_speaker,
                                          unknown_speaker))], []

    try:
        K.play = record
        K.targets = three_devices
        K.endpoint_state = lambda: (set(), set(), dict(gains))
        K.CFG["active"] = True
        K.CFG["log"] = True             # the redirected file, not the app's
        K.CFG["amp_percent"] = 1.0
        K.CFG["freq_hz"] = 20
        K.CFG["duration_s"] = 0.4

        K.CFG["amp_correction"] = False
        played.clear()
        engine.send(" (test)")
        peaks = dict(played)
        check("switched off, every device gets exactly what was set",
              all(abs(p - 0.01) < 1e-6 for p in peaks.values()),
              {n: round(p, 5) for n, p in peaks.items()})

        K.CFG["amp_correction"] = True
        played.clear()
        engine.send(" (test)")
        peaks = dict(played)
        quiet, loud = peaks[quiet_speaker], peaks[loud_speaker]
        check("switched on, the quiet output is raised",
              quiet > 0.01 * 30, f"{quiet:.5f}")
        check("and the one at full volume is left alone",
              abs(loud - 0.01) < 1e-6, f"{loud:.5f}")
        # The whole point, stated as the thing that has to be true: after
        # Windows has done its bit, both arrive at the level that was set.
        arrives_quiet = quiet * gains[K._plain(quiet_speaker)]
        arrives_loud = loud * gains[K._plain(loud_speaker)]
        check("what ARRIVES is the same 1 % on both",
              abs(arrives_quiet - 0.01) < 1e-4
              and abs(arrives_loud - 0.01) < 1e-4,
              f"quiet {arrives_quiet:.5f}, loud {arrives_loud:.5f}")
        check("and never louder than the setting at full volume",
              arrives_quiet <= 0.01 + 1e-9 and arrives_loud <= 0.01 + 1e-9,
              f"quiet {arrives_quiet:.5f}, loud {arrives_loud:.5f}")
        # A device Core Audio said nothing about must be left exactly as set -
        # correcting by a figure that was never read is worse than not
        # correcting at all.
        check("a device with no reading is not corrected by guesswork",
              abs(peaks[unknown_speaker] - 0.01) < 1e-6,
              f"{peaks[unknown_speaker]:.5f}")

        # The log has to say what LEFT the machine. With only the setting in
        # it, a pulse sent at 38 % would be recorded as the 1 % in the window -
        # and the next person looking into "the speakers still sleep" would be
        # reading about a pulse that never happened.
        written = K.LOG_PATH.read_text(encoding="utf-8").splitlines()[-1]
        check("and the log says what really went out, not just the setting",
              "1.0 % -> " in written and "%" in written.split("->")[1],
              written)
        # And how the device behaved while it went out. A pulse can be
        # reported as sent and still not be heard - that has happened - and
        # these three numbers are the only trace
        # of the device itself that the log can hold. Summed over the three
        # stand-in devices: 3 x 0.02 s opening, 3 x 0.41 s writing.
        check("and how the device behaved while it did, not only what it was told",
              "[open 0.06 s, write 1.23 s, latency 0.110 s]" in written, written)

        # --- which endpoint the figure is read off -------------------------
        # The failure this pairing exists for: an audio device plugged back in
        # on a different USB port, so Windows renamed the output from
        # "(4 - USB ...)" to "(USB ...)" and kept the old endpoint beside the
        # new one for a while. Both reduce to one key, so the correction was
        # dropped - and pulse after pulse went out at the bare setting, each
        # logged as an ordinary success, while the speakers slept through them.
        twin_a = "Speakers (4 - USB Advanced Audio Device)"
        twin_b = "Speakers (USB Advanced Audio Device)"
        twin_c = "Speakers (5 - USB Advanced Audio Device)"
        both = {K._plain(twin_a): 0.03, K._plain(twin_b): 0.5}
        check("the twins share one key, so only the full name tells them apart",
              K._key(twin_a) == K._key(twin_b) == K._key(twin_c),
              sorted({K._key(twin_a), K._key(twin_b), K._key(twin_c)}))
        by_name = (K.gain_for(twin_a, both), K.gain_for(twin_b, both))
        check("the full name answers, not whichever twin was walked last",
              by_name == (0.03, 0.5), by_name)
        # The key still has to answer when the full name cannot: the readings
        # and the device list are taken on different scans, so a speaker
        # replugged in between is known to Core Audio under a name the pulse
        # does not use yet.
        one_only = {K._plain(twin_a): 0.03}
        fallback = K.gain_for(twin_b, one_only)
        check("and the key still answers when the full name is not there",
              fallback == 0.03, fallback)
        # ... but never for an endpoint that is there and would not say. Its
        # twin of the same model may be turned right down, and borrowing that
        # figure raises a pulse on a speaker at full volume until it is heard.
        refused = {K._plain(twin_a): 0.03, K._plain(twin_b): None}
        own = K.gain_for(twin_b, refused)
        check("a device that would not say is not corrected by its twin",
              own is None, own)
        # Nor may the key answer for a renamed device while one of the
        # endpoints under it would not say: that one may be the device itself.
        renamed = K.gain_for(twin_c, refused)
        check("nor is a renamed one, while an endpoint under its key is silent",
              renamed is None, renamed)
        # And with every endpoint under the key answering, only while there
        # is one figure to give. Two different ones
        # under a single key cannot say which belongs to this device, and
        # correcting by the wrong one is the one thing this feature must never
        # do - a speaker at full volume raised by its twin's -30 dB is audible.
        K.LOG_PATH.write_text("", encoding="utf-8")
        K._collided_endpoints.clear()
        clash = K.gain_for(twin_c, both)
        check("two different figures under one key give none at all",
              clash is None, clash)
        # The silent half of that failure: the correction switching itself off
        # left no trace anywhere. The only sign was the missing "-> ... %" in a
        # log line that otherwise read like a success.
        said = K.LOG_PATH.read_text(encoding="utf-8")
        check("and it is said out loud instead of failing silently",
              "correction" in said and twin_c in said, said.strip() or "(empty)")
        K.gain_for(twin_c, both)
        again = K.LOG_PATH.read_text(encoding="utf-8").count("correction")
        check("once per device, not on every pulse", again == 1, again)
        # And forgotten as soon as THAT device can be answered for again -
        # otherwise a collision that clears up and comes back a week later
        # stays quiet for ever. Asked about twin_c, the one that is actually in
        # the set: asking about a device that never collided would leave this
        # green whether the set is ever cleared or not (proved by sabotage - it
        # was written that way first and caught nothing).
        settled = dict(both)
        settled[K._plain(twin_c)] = 0.1     # it has a reading of its own now
        K.gain_for(twin_c, settled)
        check("and the complaint is dropped once it can be answered again",
              K._plain(twin_c) not in K._collided_endpoints,
              sorted(K._collided_endpoints))

        # The log alone was not enough: nobody opens it until something is
        # already wrong, and here nothing looks wrong - pulses keep going out.
        # So the collision is in the window too, for as long as it lasts, and
        # only for the devices still being asked about. Otherwise the window
        # would go on blaming a collision nobody is checking for any more.
        def twin_warnings():
            # What the window draws, not what some list in between holds.
            return [args for key, args in K.problems_to_show()
                    if key == "warn_twin"]

        def pulse(*names):
            K.targets = lambda devices=None: (
                [{"name": name, "index": i, "samplerate": 48000,
                  "channels": 2} for i, name in enumerate(names)], [])
            engine.note_the_mute({K._key(name) for name in names})
            engine.send(" (test)")

        def logged_twins():
            return K.LOG_PATH.read_text(encoding="utf-8").count(
                "correction does not apply")

        K.PROBLEMS.clear()
        K._collided_endpoints.clear()
        K.LOG_PATH.write_text("", encoding="utf-8")
        K.endpoint_state = lambda: (set(), set(), dict(both))
        pulse(twin_c)
        pulse(twin_c)
        check("a collision is shown in the window, once",
              twin_warnings() == [{"name": twin_c}], twin_warnings())
        # Another thread rewriting PROBLEMS (a link that opened after all)
        # must not take the collision with it: it is reported only when it
        # starts, so a line lost that way never came back.
        K.PROBLEMS[:] = []
        check("and stays there whatever happens to the other problems",
              twin_warnings() == [{"name": twin_c}], twin_warnings())
        # Core Audio not answering for a while says nothing about the twins:
        # the line stays, and is not logged a second time once it answers.
        K.endpoint_state = lambda: None
        pulse(twin_c)
        check("and while Core Audio would not answer",
              twin_warnings() == [{"name": twin_c}], twin_warnings())
        K.endpoint_state = lambda: (set(), set(), dict(both))
        pulse(twin_c)
        check("without being logged again when it answers once more",
              logged_twins() == 1, logged_twins())
        settled_state = dict(both)
        settled_state[K._plain(twin_c)] = 0.1
        K.endpoint_state = lambda: (set(), set(), dict(settled_state))
        pulse(twin_c)
        check("and leaves it once that device can be answered for again",
              twin_warnings() == [], twin_warnings())
        K.endpoint_state = lambda: (set(), set(), dict(both))
        pulse(twin_c)
        K.CFG["amp_correction"] = False
        pulse(twin_c)
        check("and once the correction is switched off",
              twin_warnings() == [], twin_warnings())
        K.CFG["amp_correction"] = True
        pulse(twin_c)
        pulse(twin_b)                   # answered by its own full name
        check("and once that speaker is no longer pulsed",
              twin_warnings() == [], twin_warnings())
        # Two models can each have a twin at once. One of them settling must
        # take only its own line off the window.
        other_a = "Monitor (1 - Example HDMI Audio)"
        other_b = "Monitor (2 - Example HDMI Audio)"
        other_c = "Monitor (3 - Example HDMI Audio)"
        two_clashes = dict(both)
        two_clashes.update({K._plain(other_a): 0.2, K._plain(other_b): 0.7})
        K.endpoint_state = lambda: (set(), set(), dict(two_clashes))
        pulse(twin_c, other_c)
        check("two collisions at once are both shown",
              twin_warnings() == [{"name": twin_c}, {"name": other_c}],
              twin_warnings())
        one_settled = dict(two_clashes)
        one_settled[K._plain(twin_c)] = 0.1
        K.endpoint_state = lambda: (set(), set(), dict(one_settled))
        pulse(twin_c, other_c)
        check("and one of them settling leaves the other in the window",
              twin_warnings() == [{"name": other_c}], twin_warnings())
        K.PROBLEMS.clear()
        K._collided_endpoints.clear()

        # The same thing through send(), which is where it actually mattered -
        # and in the shape it really takes. targets() never picks two devices
        # that share a key, so it is ONE speaker being pulsed while the other
        # endpoint of its model hangs about beside it, turned down.
        K.targets = lambda devices=None: (
            [{"name": twin_b, "index": 0, "samplerate": 48000,
              "channels": 2}], [])
        K.endpoint_state = lambda: (set(), set(), dict(both))
        engine.note_the_mute({K._key(twin_b)})
        played.clear()
        engine.send(" (test)")
        peaks = dict(played)
        check("the speaker pulsed is corrected by its own endpoint, not its "
              "twin's",
              set(peaks) == {twin_b}
              and abs(peaks[twin_b] - 0.01 / 0.5) < 1e-6,
              {n: round(p, 5) for n, p in peaks.items()})
        # And when that very endpoint would not say, the pulse goes out as
        # set - not raised by the twin's 0.03 to 33 times the setting.
        K.endpoint_state = lambda: (set(), {K._key(twin_b)}, dict(refused))
        engine.note_the_mute({K._key(twin_b)})
        played.clear()
        engine.send(" (test)")
        peaks = dict(played)
        check("and goes out exactly as set when its endpoint would not say",
              set(peaks) == {twin_b} and abs(peaks[twin_b] - 0.01) < 1e-6,
              {n: round(p, 5) for n, p in peaks.items()})
        K.targets = three_devices
        K.endpoint_state = lambda: (set(), set(), dict(gains))
        engine.note_the_mute(set())

        # A reading that fails must drop the attenuations rather than keep
        # them: they are a measurement of a moment, and correcting by a stale
        # one raises the pulse on the strength of a slider position that may
        # have moved minutes ago.
        K.endpoint_state = lambda: None
        engine.gains = dict(gains)
        engine.note_the_mute({K._key(quiet_speaker)})
        check("a failed reading forgets the attenuations instead of aging them",
              engine.gains == {}, engine.gains)
        played.clear()
        engine.send(" (test)")
        peaks = dict(played)
        check("so a pulse during that failure goes out exactly as set",
              all(abs(p - 0.01) < 1e-6 for p in peaks.values()),
              {n: round(p, 5) for n, p in peaks.items()})
    finally:
        K.play, K.targets = saved_play, saved_targets
        K.endpoint_state = saved_state
        K._collided_endpoints.clear()
        K.PROBLEMS[:] = saved_problems
        (engine.gains, engine.error_items, engine.retries, engine.seen,
         engine.muted) = saved_engine
        K.CFG.clear()
        K.CFG.update(saved_cfg)


# ------------------------------------------------------------ settings file

RUNTIME_ONLY = {"window_geometry"}      # the app writes these for itself


def test_config_encoding():
    """A settings file saved by Notepad starts with a BOM. The app has to read
    it anyway - otherwise everything the user set silently falls back to the
    defaults, and nothing on screen says so."""
    print("settings file encoding")
    import tempfile
    folder = Path(tempfile.mkdtemp())
    try:
        path = folder / "config.json"
        content = json.dumps({"interval_s": 42}, ensure_ascii=False)
        path.write_text(content, encoding="utf-8-sig")     # as Notepad saves
        check("a file with a BOM is read",
              K.read_json(path)["interval_s"] == 42)
        # the counter-case: this is exactly what used to break
        try:
            json.loads(path.read_text(encoding="utf-8"))
            plain_utf8_fails = False
        except ValueError:
            plain_utf8_fails = True
        check("and it really would have failed without the fix",
              plain_utf8_fails)
        path.write_text(content, encoding="utf-8")         # and without a BOM
        check("a file without a BOM is read too",
              K.read_json(path)["interval_s"] == 42)
    finally:
        for leftover in folder.glob("*"):
            leftover.unlink()
        folder.rmdir()


def test_problems():
    """Trouble that happens where nothing can be printed.

    A packaged build has no console - sys.stdout is None and print() does
    nothing at all - so anything reported that way was invisible to everyone
    who did not run the app from the sources. A damaged config.json is the
    worst one to lose quietly: the chosen speakers live in that file, so the
    app would go on pulsing at the wrong output while the user thinks nothing
    has changed.
    """
    print("problems that have nowhere to be printed")
    import tempfile
    folder = Path(tempfile.mkdtemp())
    was_path, was_problems = K.CFG_PATH, list(K.PROBLEMS)
    was_language, was_log = K.texts.language(), K.CFG.get("log", True)
    try:
        # goes to the redirected file, not the app's - and without this the
        # check below would break the moment someone unticked "write a log
        # file" in the window, for a reason that has nothing to do with it
        K.CFG["log"] = True
        K.PROBLEMS.clear()
        K.CFG_PATH = folder / "config.json"
        K.CFG_PATH.write_text("{ this is not json", encoding="utf-8")
        cfg = K.load_cfg()
        check("a damaged settings file is noticed",
              [key for key, _ in K.PROBLEMS] == ["warn_config"], K.PROBLEMS)
        check("and the defaults are used in the meantime",
              cfg["interval_s"] == K.DEFAULTS["interval_s"])

        # Once, not once per read. Said every time, a log that cannot be
        # written would repeat itself on every single line.
        K.load_cfg()
        check("and it is said once, not on every read",
              len(K.PROBLEMS) == 1, K.PROBLEMS)

        # Kept as a key plus arguments. A finished sentence could not be shown
        # in the window's language AND written to the log in English - which
        # is the rule for every line the log carries.
        # PROBLEMS may be empty here - that is one of the failures above, and
        # a test that blows up on it would take the rest of the file with it
        # and report nothing about the checks that come after.
        key, args = K.PROBLEMS[0] if K.PROBLEMS else ("warn_config", {})
        K.texts.set_language("cs")
        czech = K.texts.t(key, **args)
        K.texts.set_language("en")
        english = K.texts.t(key, **args)
        check("the window can say it in Czech", "výchozí" in czech, czech)
        check("and the log in English, out of the same problem",
              "defaults" in english and english != czech, english)

        # ... and it really reaches the log file, in English, while the window
        # is set to Czech. The log is always English, whatever the window
        # speaks.
        K.texts.set_language("cs")
        K.PROBLEMS[:] = [("warn_config", {"error": "a broken file"})]
        K.log_pending_problems()
        written = K.LOG_PATH.read_text(encoding="utf-8")
        check("the log file gets it, in English even with a Czech window",
              "defaults are in use" in written, written.strip()[-90:])

        # the counter-case: a file that reads fine must leave nothing behind
        K.PROBLEMS.clear()
        K.CFG_PATH.write_text(json.dumps({"interval_s": 42}), encoding="utf-8")
        K.load_cfg()
        check("a readable file leaves nothing to report",
              K.PROBLEMS == [], K.PROBLEMS)
    finally:
        K.texts.set_language(was_language)
        K.CFG["log"] = was_log
        K.CFG_PATH = was_path
        K.PROBLEMS[:] = was_problems
        for leftover in folder.glob("*"):
            leftover.unlink()
        folder.rmdir()


def test_unhandled_errors_reach_the_log():
    """An error nothing caught leaves its trace in the log.

    The packaged build has no console: an error that ends the app, a thread or
    a window callback used to go nowhere at all - Tk prints callback errors to
    sys.stderr, which is None there, and the log showed only a "Start." with no
    "Ended." before it.
    """
    print("unhandled errors reach the log")
    import threading
    needed = ("install_crash_hooks", "log_crash")
    if not all(hasattr(K, name) for name in needed):
        check("the app has its own handlers for unhandled errors", False,
              f"missing: {[n for n in needed if not hasattr(K, n)]}")
        return

    # Importing must leave the hooks alone. The tests import the app and only
    # then redirect the log; hooks taken over at import would write a test's
    # own crash into the user's real log.
    check("importing the app does not take over the error hooks",
          sys.excepthook is sys.__excepthook__
          and threading.excepthook is threading.__excepthook__)

    def raised(error):
        def deeper():
            raise error
        try:
            deeper()
        except BaseException as caught:
            return type(caught), caught, caught.__traceback__

    def written():
        return (K.LOG_PATH.read_text(encoding="utf-8")
                if K.LOG_PATH.exists() else "")

    class FakeRoot:
        pass

    was_hooks = sys.excepthook, threading.excepthook
    was_problems, was_log = list(K.PROBLEMS), K.CFG.get("log", True)
    try:
        K.CFG["log"] = True
        K.PROBLEMS.clear()
        K.LOG_PATH.write_text("", encoding="utf-8")
        K.log_crash("main", *raised(ValueError("boom one")))
        text = written()
        check("an error that ends the app is written with its type and text",
              "Unhandled error (main): ValueError: boom one" in text, text)
        check("and with where it happened",
              "test_logic.py" in text and "in deeper" in text, text)
        check("but without the folders it lives in (user's name, profile)",
              ":\\" not in text and "Users" not in text, text)

        K.log_crash("main", *raised(ValueError("boom one")))
        check("the same error twice is written once",
              written().count("boom one") == 1, written())
        K.log_crash("main", *raised(ValueError("boom two")))
        check("a different one is written again",
              "boom two" in written(), written())

        # The error's own text often carries a full path (a file that would
        # not open) - the user's profile folder must not get into the log.
        home = str(Path.home())
        K.log_crash("main", *raised(FileNotFoundError(
            f"{home}\\Documents\\settings.json")))
        check("the user's profile folder in an error text is masked",
              home not in written() and "%USERPROFILE%" in written(),
              written()[-200:])

        # The same path the way Python itself writes it: a real file error
        # quotes the name with doubled backslashes, other code uses slashes.
        who = Path.home().name
        for what, shown in (
                ("a file error", FileNotFoundError(
                    2, "No such file", f"{home}\\one\\settings.json")),
                ("a path with slashes",
                 ValueError(f"{Path.home().as_posix()}/two/settings.json"))):
            K.LOG_PATH.write_text("", encoding="utf-8")
            K.log_crash("main", *raised(shown))
            check(f"and in {what} too, however it is written",
                  "settings.json" in written() and "%USERPROFILE%" in written()
                  and f"Users\\{who}".lower() not in
                  written().replace("\\\\", "\\").replace("/", "\\").lower(),
                  written()[-300:])
        K.LOG_PATH.write_text("", encoding="utf-8")
        K.log(f"Could not open {home}\\three.txt: S-1-5-21-1-2-3-1001")
        check("and in every other line of the log",
              "Could not open %USERPROFILE%\\three.txt: S-1-5-21-..."
              in written() and "1001" not in written(), written())
        # Work and school accounts have a different kind of id.
        K.LOG_PATH.write_text("", encoding="utf-8")
        K.log("asked for S-1-12-1-11-22-33-44, got S-1-5-18")
        check("a work account's id is masked, a system one is left alone",
              "asked for S-1-12-1-..., got S-1-5-18" in written(), written())
        K.LOG_PATH.write_text("", encoding="utf-8")
        K.log(f"Could not open {home}a\\four.txt")
        check("a folder that only begins like the profile is left alone",
              f"Could not open {home}a\\four.txt" in written(), written())

        root = FakeRoot()
        K.install_crash_hooks(root)
        check("the hooks are installed when asked",
              sys.excepthook is not sys.__excepthook__
              and threading.excepthook is not threading.__excepthook__
              and callable(getattr(root, "report_callback_exception", None)))

        sys.excepthook(*raised(KeyError("main hook")))
        check("the main hook writes to the log", "main hook" in written(),
              written())

        root.report_callback_exception(*raised(TypeError("in a callback")))
        check("a window callback error is written",
              "Unhandled error (window): TypeError: in a callback" in written(),
              written())
        check("and shown in the window",
              [k for k, _ in K.PROBLEMS] == ["warn_tk"], K.PROBLEMS)

        def die(error):
            raise error
        worker = threading.Thread(target=die, args=(RuntimeError("in a thread"),),
                                  name="probe-thread")
        worker.start()
        worker.join()
        check("an error that ends a thread is written, with the thread's name",
              "Unhandled error (thread probe-thread): RuntimeError: in a thread"
              in written(), written())

        before = written()
        quiet = threading.Thread(target=die, args=(SystemExit(0),))
        quiet.start()
        quiet.join()
        check("a thread that simply exits is not an error",
              written() == before, written()[len(before):])
    finally:
        sys.excepthook, threading.excepthook = was_hooks
        K.CFG["log"] = was_log
        K.PROBLEMS[:] = was_problems


def test_a_hard_crash_is_reported_by_the_next_start():
    """A crash Python itself cannot handle reaches the log at the next start.

    An access violation inside a driver or the audio library ends the process
    before any Python hook runs. faulthandler writes the stack into a file
    kept open for the whole run; the next start copies it into the log.
    """
    print("a hard crash is reported by the next start")
    import faulthandler
    import tempfile
    needed = ("start_crash_trace", "stop_crash_trace", "CRASH_TRACE")
    if not all(hasattr(K, name) for name in needed):
        check("the app keeps a crash trace", False,
              f"missing: {[n for n in needed if not hasattr(K, n)]}")
        return
    folder = Path(tempfile.mkdtemp())
    was_trace, was_log = K.CRASH_TRACE, K.CFG.get("log", True)
    was_problems = list(K.PROBLEMS)
    try:
        K.CFG["log"] = True
        K.PROBLEMS.clear()
        K.CRASH_TRACE = folder / "crash-trace.txt"
        K.CRASH_TRACE.write_text(
            "Windows fatal exception: access violation\n\n"
            "Current thread 0x00001234 (most recent call first):\n"
            '  File "C:\\Users\\Someone\\Apps\\windows\\keep_alive.py", '
            "line 950 in play\n", encoding="utf-8")
        K.LOG_PATH.write_text("", encoding="utf-8")
        K.start_crash_trace()
        written = K.LOG_PATH.read_text(encoding="utf-8")
        check("the previous run's crash is copied into the log",
              "access violation" in written and "line 950 in play" in written,
              written)
        check("with file names only, not the user's folders",
              "Users" not in written and ":\\" not in written
              and "windows/keep_alive.py" in written, written)
        check("the trace is armed for this run", faulthandler.is_enabled())
        # Emptied at once, not only at a clean end: a run that crashes too
        # would otherwise hand the next start the old trace a second time.
        check("on an emptied file, so an old crash is never reported twice",
              K.CRASH_TRACE.stat().st_size == 0, K.CRASH_TRACE.stat().st_size)
        # Something written into the trace during a run that then ends
        # cleanly (a Windows exception that was handled after all) is not a
        # crash, and the next start must not call it one.
        faulthandler.dump_traceback(K._trace_file)
        K.stop_crash_trace()
        check("a clean end disarms it", not faulthandler.is_enabled())
        check("and leaves the file empty, so the next start says nothing",
              K.CRASH_TRACE.read_text(encoding="utf-8") == "",
              K.CRASH_TRACE.read_text(encoding="utf-8"))

        # The counter-case: an empty trace is a clean previous run.
        K.LOG_PATH.write_text("", encoding="utf-8")
        K.start_crash_trace()
        K.stop_crash_trace()
        check("a clean previous run writes nothing",
              K.LOG_PATH.read_text(encoding="utf-8") == "",
              K.LOG_PATH.read_text(encoding="utf-8"))

        # The log cannot take the trace (locked, read-only, switched off): the
        # trace is the only record of that crash and must not be emptied.
        K.CRASH_TRACE.write_text("Windows fatal exception: access violation\n",
                                 encoding="utf-8")
        was_log_path = K.LOG_PATH
        K.LOG_PATH = folder          # a folder: every write to it fails
        try:
            K.start_crash_trace()
            K.stop_crash_trace()
        finally:
            K.LOG_PATH = was_log_path
        kept = K.CRASH_TRACE.with_name("crash-trace.1.txt")
        check("a trace the log could not take is kept aside, not emptied",
              kept.exists() and "access violation"
              in kept.read_text(encoding="utf-8"),
              kept.read_text(encoding="utf-8") if kept.exists() else "none")

        # A damaged or enormous trace must not hold up the start or flood
        # the log: it is cut by size, by line count and by line length.
        K.CRASH_TRACE.write_text("x" * 500_000 + "\n" + "line\n" * 5000,
                                 encoding="utf-8")
        K.LOG_PATH.write_text("", encoding="utf-8")
        K.start_crash_trace()
        K.stop_crash_trace()
        lines = K.LOG_PATH.read_text(encoding="utf-8").splitlines()
        check("a huge trace is cut to size",
              0 < len(lines) <= K.CRASH_TRACE_LINES + 2
              and max(len(line) for line in lines) < 400,
              (len(lines), max((len(line) for line in lines), default=0)))

        # A trace that cannot be set up must be said, not swallowed. A folder
        # in place of the file makes opening it fail.
        K.PROBLEMS.clear()
        K.CRASH_TRACE = folder / "is-a-folder"
        K.CRASH_TRACE.mkdir()
        K.start_crash_trace()
        check("a trace that cannot be set up is reported",
              [k for k, _ in K.PROBLEMS] == ["warn_trace"], K.PROBLEMS)
        K.stop_crash_trace()
    finally:
        if faulthandler.is_enabled():
            K.stop_crash_trace()
        K.CRASH_TRACE = was_trace
        K.CFG["log"] = was_log
        K.PROBLEMS[:] = was_problems
        for leftover in folder.glob("*"):
            if leftover.is_dir():
                leftover.rmdir()
            else:
                leftover.unlink()
        folder.rmdir()


def test_windows_crash_records_reach_the_log():
    """A crash Windows recorded is copied into the log by the next start.

    The trace file covers a crash below Python only when faulthandler got to
    write it. Windows writes its own record ("Application Error", 1000) for
    every crash of the process; the next start reads it and copies it in -
    once, whatever happened to the log since.
    """
    print("crash records of Windows reach the log")
    needed = ("report_windows_crashes",)
    if not all(hasattr(K, name) for name in needed):
        check("the app reads the crash records of Windows", False,
              f"missing: {[n for n in needed if not hasattr(K, n)]}")
        return
    exe = r"C:\Program Files\Da Keep Speakers Alive\DaKeepSpeakersAlive.exe"
    sid = "S-1-5-21-1-2-3-1001"

    def record(report, when="2026-11-30T21:24:12.4145590Z", path=exe,
               module="_ctypes.pyd", code="c0000005"):
        return (
            "<Event xmlns='http://schemas.microsoft.com/win/2004/08/events/"
            "event'><System><Provider Name='Application Error'/><EventID>1000"
            f"</EventID><TimeCreated SystemTime='{when}'/><Security UserID="
            f"'{sid}'/></System><EventData>"
            "<Data Name='AppName'>DaKeepSpeakersAlive.exe</Data>"
            f"<Data Name='ModuleName'>{module}</Data>"
            f"<Data Name='ExceptionCode'>{code}</Data>"
            "<Data Name='ProcessId'>0x14cf4</Data>"
            "<Data Name='ProcessCreationTime'>0x1dd8111224b5ff5</Data>"
            f"<Data Name='AppPath'>{path}</Data>"
            f"<Data Name='ModulePath'>C:\\Users\\Someone\\{module}</Data>"
            f"<Data Name='IntegratorReportId'>{report}</Data>"
            "</EventData></Event>")

    asked = []

    def windows(events, exit_code=0):
        def run(args):
            asked.append(args)
            if args[0].lower().endswith("whoami.exe"):
                return 0, f'"pc\\someone","{sid}"\r\n'.encode(), b""
            # /uni:true: the output is UTF-16 with a byte order mark, the
            # error text UTF-16 without one - both as measured
            return (exit_code, "".join(events).encode("utf-16"),
                    "query refused".encode("utf-16-le"))
        return run

    def written():
        return (K.LOG_PATH.read_text(encoding="utf-8")
                if K.LOG_PATH.exists() else "")

    previous = K.LOG_PATH.with_suffix(".log.1")
    was_log = K.CFG.get("log", True)
    was_previous = previous.read_bytes() if previous.exists() else None
    try:
        K.CFG["log"] = True
        K.LOG_PATH.write_text("", encoding="utf-8")
        previous.unlink(missing_ok=True)
        ours = record("84e43fa0-a9d5-4a98-bfcf-16d6ba4d494c")
        someone_elses = record("11111111-2222-3333-4444-555555555555",
                               path=r"C:\Temp\copy\DaKeepSpeakersAlive.exe")
        K.report_windows_crashes(exe, run=windows([ours, someone_elses]))
        text = written()
        check("a crash of this program is copied into the log",
              "[report 84e43fa0-a9d5-4a98-bfcf-16d6ba4d494c]" in text
              and "_ctypes.pyd" in text and "c0000005" in text, text)
        check("but not one of another copy of it",
              "11111111" not in text, text)
        check("with the module's name only, not where it lives",
              "Users" not in text and ":\\" not in text, text)
        query = next((a for a in asked
                      if a[0].lower().endswith("wevtutil.exe")), [])
        check("the query names this program, this user and 14 days",
              any("DaKeepSpeakersAlive.exe" in a and sid in a
                  and "1209600000" in a for a in query), query)
        # By the full path of the system folder: a bare name is looked up
        # in the program's own folder and the current one first.
        check("both tools are run from the Windows system folder",
              len(asked) >= 2 and all(Path(a[0]).is_absolute()
                                      and Path(a[0]).parent.name.lower()
                                      == "system32" for a in asked),
              [a[0] for a in asked])
        K.LOG_PATH.write_text("", encoding="utf-8")
        K.report_windows_crashes(exe, run=windows([ours, ours]))
        check("the same record twice in one answer is written once",
              written().count("84e43fa0") == 1, written())
        K.LOG_PATH.write_text("", encoding="utf-8")
        K.report_windows_crashes(exe, run=windows([ours]))

        K.report_windows_crashes(exe, run=windows([ours]))
        check("the same record is not copied twice",
              written().count("84e43fa0") == 1, written())
        K.LOG_PATH.rename(previous)
        K.report_windows_crashes(exe, run=windows([ours]))
        check("not even after the log has rotated",
              "84e43fa0" not in written(), written())

        no_id = record("")
        K.report_windows_crashes(exe, run=windows([no_id]))
        K.report_windows_crashes(exe, run=windows([no_id]))
        check("a record without an id is marked by its process, once",
              written().count("[run 0x14cf4-0x1dd8111224b5ff5]") == 1,
              written())

        many = [record(f"00000000-0000-0000-0000-{n:012d}") for n in range(13)]
        K.LOG_PATH.write_text("", encoding="utf-8")
        previous.unlink(missing_ok=True)
        K.report_windows_crashes(exe, run=windows(many))
        text = written()
        check("at most 10 records, then how many more",
              text.count("[report ") == 10 and "...and 3 more" in text, text)
        # Windows answers newest first (/rd:true): the newest ten are the
        # ones shown, written oldest first like the rest of the log.
        check("and those ten are the newest, oldest of them first",
              "000000000000]" in text and "000000000012]" not in text
              and text.index("000000000009]") < text.index("000000000000]"),
              text)

        K.LOG_PATH.write_text("", encoding="utf-8")
        K.report_windows_crashes(exe, run=windows([], exit_code=5))
        check("a query that fails is said in the log, with Windows' reason",
              "Could not read the crash records of Windows" in written()
              and "query refused" in written(), written())

        def refusing(args):
            if args[0].lower().endswith("whoami.exe"):
                return 0, f'"pc\\someone","{sid}"\r\n'.encode(), b""
            raise OSError(f"could not run {args} for {sid}")
        K.LOG_PATH.write_text("", encoding="utf-8")
        K.report_windows_crashes(exe, run=refusing)
        check("and the user's SID does not get into the log with it",
              "Could not read" in written() and sid not in written(),
              written())

        asked.clear()
        K.report_windows_crashes(r"C:\Apps\Da Keep'.exe", run=windows([ours]))
        check("a program name that does not fit the query is never put in it",
              not any(a[0].lower().endswith("wevtutil.exe") for a in asked),
              asked)
    finally:
        K.CFG["log"] = was_log
        previous.unlink(missing_ok=True)
        if was_previous is not None:
            previous.write_bytes(was_previous)


def test_crash_lines_cannot_flood_the_log():
    """Errors whose text changes every time each look new: capped per run.
    Blocks from several threads at once stay whole."""
    print("crash lines cannot flood the log")
    import threading
    if not hasattr(K, "CRASH_ENTRIES"):
        check("the app caps the unhandled errors it writes", False,
              "no CRASH_ENTRIES")
        return
    was_log, was_said = K.CFG.get("log", True), set(K._crashes_said)

    def raised(text):
        def deeper():
            raise RuntimeError(text)
        try:
            deeper()
        except RuntimeError as caught:
            return type(caught), caught, caught.__traceback__
    try:
        K.CFG["log"] = True
        K._crashes_said.clear()
        K.LOG_PATH.write_text("", encoding="utf-8")
        for n in range(K.CRASH_ENTRIES + 15):
            K.log_crash("window", *raised(f"changing text {n}"))
        text = K.LOG_PATH.read_text(encoding="utf-8")
        check("no more than the cap, then one line that says so",
              text.count("Unhandled error (") == K.CRASH_ENTRIES
              and text.count("not written any more") == 1,
              (text.count("Unhandled error ("), text.count("not written")))

        # Twenty threads at once: every header must be followed by its own
        # frames, never by another thread's header.
        K._crashes_said.clear()
        K.LOG_PATH.write_text("", encoding="utf-8")
        start = threading.Barrier(20)

        def one(n):
            start.wait()
            K.log_crash(f"thread t{n}", *raised(f"together {n}"))
        workers = [threading.Thread(target=one, args=(n,)) for n in range(20)]
        for w in workers:
            w.start()
        for w in workers:
            w.join()
        lines = [l.split("  ", 1)[1] for l in
                 K.LOG_PATH.read_text(encoding="utf-8").splitlines()]
        broken = [i for i, l in enumerate(lines) if l.startswith("Unhandled")
                  and not all(x.startswith("  at ") for x in lines[i + 1:i + 3])]
        check("blocks written from several threads at once stay whole",
              not broken and len(lines) == 60, (broken[:3], len(lines)))
    finally:
        K.CFG["log"] = was_log
        K._crashes_said.clear()
        K._crashes_said.update(was_said)


def test_a_test_copy_cannot_pulse_or_touch_the_scheduler():
    """In test mode (--crash) the copy's tray icon and window are live for a
    few seconds; a click there must not pulse the speakers or change the
    user's logon task."""
    print("a test copy cannot pulse or touch the scheduler")
    was_crash, was_quiet, was_dialog = K.CRASH, K._quiet, K.NO_DIALOG
    asked = []
    try:
        K.CRASH = "none"
        # No message box whatever happens: on code without the guard this
        # check is supposed to fail, not to put a dialog in front of the user
        # (it did once). Every command is recorded, none is run.
        K.NO_DIALOG = True
        K._quiet = lambda command: (asked.append(command), False)[1]
        K.ENGINE.pulse_now = False
        K.ENGINE.request_pulse()
        check("a pulse asked for in test mode is not sent",
              K.ENGINE.pulse_now is False)
        K.autostart_set(True)
        K.autostart_set(False)
        check("and Task Scheduler is not touched", asked == [], asked)
    finally:
        K.CRASH, K._quiet, K.NO_DIALOG = was_crash, was_quiet, was_dialog
        K.ENGINE.pulse_now = False
        K.ENGINE.wake.clear()


def test_one_copy_per_data_folder():
    """Two copies must never share one data folder (log, settings, trace).

    The single-instance lock is skipped in test mode (--crash), so a test copy
    can run next to the installed app - but only with a data folder of its
    own: on the same one it would empty the running copy's crash trace.
    """
    print("one copy per data folder")
    import tempfile
    if not hasattr(K, "data_folder_in_use"):
        check("the app locks its data folder", False, "no data_folder_in_use")
        return
    one = Path(tempfile.mkdtemp())
    two = Path(tempfile.mkdtemp())
    try:
        check("a free data folder is not in use",
              K.data_folder_in_use(one) is False)
        check("a folder already held is in use",
              K.data_folder_in_use(one) is True)
        check("the same folder written differently is still the same",
              K.data_folder_in_use(Path(str(one).upper())) is True)
        check("another folder is free all the same",
              K.data_folder_in_use(two) is False)
    finally:
        K.release_data_folders()
        one.rmdir()
        two.rmdir()


def test_config_template():
    print("config.default.json")
    template = K.read_json(Path(K.HERE) / "config.default.json")
    shipped = {k: v for k, v in template.items() if not k.startswith("_")}
    expected = {k: v for k, v in K.DEFAULTS.items() if k not in RUNTIME_ONLY}
    check("the shipped file lists exactly the settings the app has",
          set(shipped) == set(expected),
          f"only in the file: {sorted(set(shipped) - set(expected))}, "
          f"only in the app: {sorted(set(expected) - set(shipped))}")
    differ = [k for k in sorted(set(shipped) & set(expected))
              if shipped[k] != expected[k]]
    check("and the same values", not differ, f"differ: {differ}")

    # the counter-case: a drifted template must not pass
    drifted = dict(shipped)
    drifted["interval_s"] = 999
    check("a drifted value would be caught",
          any(drifted[k] != expected[k] for k in expected if k in drifted))

    check("comment keys are ignored when loading",
          all(k.startswith("_") or k in expected for k in template))


# ------------------------------------------------------------ texts

def test_texts():
    print("texts")
    check("no key exists in one language only", not texts.missing(),
          str(texts.missing()))

    # A placeholder that exists in one language and not in the other blows up
    # only when that text is actually shown - usually at the customer's.
    import re
    bad = []
    for key in texts.CS:
        cs = set(re.findall(r"{(\w+)}", texts.CS[key]))
        en = set(re.findall(r"{(\w+)}", texts.EN.get(key, "")))
        if cs != en:
            bad.append(key)
    check("both languages use the same placeholders", not bad, str(bad))

    texts.set_language("cs")
    check("Czech plural: 1 minuta", K.interval_label(60) == "1 minuta",
          K.interval_label(60))
    check("Czech plural: 3 minuty", K.interval_label(180) == "3 minuty",
          K.interval_label(180))
    check("Czech plural: 10 minut", K.interval_label(600) == "10 minut",
          K.interval_label(600))
    check("seconds below a minute", K.interval_label(30) == "30 sekund")
    check("Czech decimal comma", K.number(0.4) == "0,4", K.number(0.4))
    texts.set_language("en")
    check("English needs no plural table",
          K.interval_label(60) == "1 minute", K.interval_label(60))
    check("English keeps the decimal point", K.number(0.4) == "0.4")

    # The repeat switch names its spacing and its length. The spacing is
    # filled in from the engine, so it has to come out of the text as the
    # engine's number and not as a figure written into it by hand...
    # Filled in with a number the engine does NOT use: asked with its real
    # value, a text with that same figure typed into it passed just as well.
    probe = K.Engine.FOLLOW_UP_S + 2
    for language in ("cs", "en"):
        texts.set_language(language)
        label = K.tx("sw_wake_repeat", s=probe)
        check(f"the repeat switch gives the engine's spacing ({language})",
              f" {probe} " in label and "{" not in label
              and f" {K.Engine.FOLLOW_UP_S} " not in label, label)
    # ... while "a minute" is written in words in both languages, so the
    # constants have to keep adding up to one.
    cover = K.Engine.FOLLOW_UP_S * K.Engine.FOLLOW_UPS
    check("and the pulses it promises cover the minute its text says",
          cover == 60, cover)
    texts.set_language(K.CFG.get("language", "cs"))


def test_one_endpoint_that_will_not_answer():
    """One difficult output must not throw away what all the others said.

    Asking Core Audio walks every active endpoint one by one, and any of them
    can refuse - a device being unplugged half way through the walk is
    ordinary. Letting that failure out would mean the whole answer comes back
    as "cannot tell", and the un-mute pulse would quietly never happen again
    while it lasted.

    The other half matters just as much: a device that could not be read has
    to count as SILENT. Dropping it out of the set instead would look exactly
    like it becoming audible, and would pulse at a device nobody touched.

    Talks to the real Core Audio of this machine - only _endpoint_volume() is
    stood in for, so the walk itself is the real one. Asked through
    endpoint_state() rather than _read_endpoints() on purpose: that is the door
    the app uses, and a broken walk then shows up as a red check rather than as
    a stack trace.
    """
    print("one endpoint that will not answer")
    saved = K._endpoint_volume
    try:
        # Counted by how many endpoints the walk really visits, NOT by how many
        # keys come back: _key() drops the port number, so two outputs of the
        # same model collapse into one key and a count taken from the set would
        # go red over working code.
        walked = []

        def every_other_one_is_muted(device):
            # Deliberately NOT "muted, 1.0" for all of them. With everything
            # muted, the set of muted devices and the set of readings are the
            # same thing - so a check comparing them passes even if the
            # attenuation were only ever recorded for muted devices, which
            # would leave the correction dead for every normal output. Mixing
            # the answers is what makes the comparison mean anything.
            #
            # The name is read HERE, while the COM pointer is still alive.
            # Keeping the pointer for later reads freed memory - it is
            # released as soon as the walk moves on, and using it afterwards
            # took the whole run down with an access violation.
            walked.append(K._friendly_name(device))
            return len(walked) % 2 == 1, 0.5 if len(walked) % 2 else 1.0

        K._endpoint_volume = every_other_one_is_muted
        answer = K.endpoint_state()
        check("Core Audio answered at all on this machine", answer is not None,
              repr(answer))
        if answer is None:
            return                          # nothing further can be told here
        everything, unsure, gains = answer
        endpoints = len(walked)
        check("the machine has endpoints to walk at all", endpoints > 0,
              endpoints)
        check("and none of them were unreadable to start with", unsure == set(),
              sorted(unsure))
        # Every endpoint that answered has to have an attenuation, muted or
        # not - the correction is for the ones that are NOT muted, so counting
        # only the muted ones would be exactly backwards. The mute sets are
        # keyed, because they are matched against the device list; the
        # attenuations are held under the full name, so they are compared as
        # such and only reduced to keys where the two have to line up.
        # No check here that the attenuations are held under the FULL name:
        # on a machine whose outputs happen to carry no port number in their
        # names - an ordinary state for many machines - _key() and
        # _plain() return the same string, and such a check passes over keyed
        # readings just as happily. Proved by sabotage: keying them by _key()
        # again left it green. It is made where it can be made to fail, in the
        # twins below, where the names are stood in for and do differ.
        walked_keys = {K._key(name) for name in walked}
        read = {K._key(n) for n, g in gains.items() if g is not None}
        check("every readable endpoint came back with an attenuation",
              read == walked_keys - unsure,
              f"gains={sorted(gains)} walked={sorted(walked_keys)}")
        check("including the ones that are not muted",
              bool(read - everything)
              or not (walked_keys - everything),
              f"gains={sorted(gains)} muted={sorted(everything)}")

        asked = []

        def refuses_the_first(device):
            asked.append(device)
            if len(asked) == 1:
                raise OSError("pretend this endpoint is being unplugged")
            return True, 1.0

        K._endpoint_volume = refuses_the_first
        silent_after, unsure_after, gains_after = K.endpoint_state()
        # Compared against every endpoint the walk visits, NOT against the
        # muted ones: the two are only the same set when the stand-in calls
        # everything muted, and a check that needs that to be true is a check
        # that breaks the moment the stand-in tells the truth.
        check("a refusing endpoint does not throw away the whole answer",
              silent_after | unsure_after == walked_keys,
              f"{sorted(silent_after | unsure_after)} vs {sorted(walked_keys)}")
        check("and it lands in 'could not tell', never in 'muted'",
              len(unsure_after) == 1 and not (unsure_after & silent_after),
              f"silent={sorted(silent_after)} unsure={sorted(unsure_after)}")
        check("and the walk went on past it, it did not stop there",
              len(asked) == endpoints, f"{len(asked)} of {endpoints}")
        # An unknown attenuation must stay unknown. A stand-in figure here
        # would be indistinguishable from a real reading of full volume, and
        # the correction would then "put back" something nobody measured.
        check("and its attenuation is not guessed",
              not (unsure_after & {K._key(n) for n, g in gains_after.items()
                                   if g is not None}),
              f"unsure={sorted(unsure_after)} gains={gains_after}")
        # Held as "would not say" rather than left out. Left out, gain_for()
        # falls back to the key and borrows the reading of a twin of the same
        # model - see the twins in test_the_volume_correction.
        check("but held as 'would not say', not left out",
              list(gains_after.values()).count(None) == 1, gains_after)

        # The counter-case: without a name there is no way to say which device
        # the trouble belongs to, so the whole reading has to admit it failed.
        saved_name = K._friendly_name
        try:
            K._friendly_name = lambda device: (_ for _ in ()).throw(
                OSError("pretend the name cannot be read"))
            check("but a nameless endpoint makes the whole reading unknown",
                  K.endpoint_state() is None, K.endpoint_state())
        finally:
            K._friendly_name = saved_name

        # Two outputs of the SAME model, plugged in at once. _key() drops the
        # port number, so both reduce to one key - and keying the readings that
        # way lost one of them to the other, in an order Core Audio decides.
        # Under the full name both survive, which is what lets gain_for() give
        # each device its own figure instead of dropping the correction.
        saved_name = K._friendly_name
        try:
            twins = ["Speakers (2- USB Audio Device)",
                     "Speakers (4- USB Audio Device)"]
            walk = []

            def same_model_twice(device):
                walk.append(device)
                return twins[(len(walk) - 1) % 2]

            def loud_then_quiet(device):
                # the second of the pair is turned right down
                return False, (1.0 if len(walk) % 2 else 0.03)

            K._friendly_name = same_model_twice
            K._endpoint_volume = loud_then_quiet
            answer = K.endpoint_state()
            if answer is not None:
                _, _, twin_gains = answer
                check("proved: the twins do share one key",
                      len({K._key(n) for n in twins}) == 1,
                      sorted({K._key(n) for n in twins}))
                # The stand-in hands out the two names in turn, so both were
                # really seen only when the walk took at least two steps - a
                # machine with one output would only ever see the first.
                if len(walk) >= 2:
                    check("both readings survive instead of one erasing the "
                          "other",
                          {K._plain(n) for n in twins} <= set(twin_gains),
                          sorted(twin_gains))
                    check("and each keeps its own figure",
                          twin_gains.get(K._plain(twins[0])) !=
                          twin_gains.get(K._plain(twins[1])),
                          twin_gains)
                    # What that buys: the device being pulsed is corrected by
                    # its own reading, not by whichever twin was walked last.
                    check("so a pulse is corrected by the right one of them",
                          K.gain_for(twins[0], twin_gains) ==
                          twin_gains[K._plain(twins[0])],
                          (K.gain_for(twins[0], twin_gains), twin_gains))
        finally:
            K._friendly_name = saved_name

        # The real thing, unmocked: the attenuation has to be a factor between
        # nothing and everything. A reading outside that range would either
        # silence the pulse or multiply it without limit.
        K._endpoint_volume = saved
        live = K.endpoint_state()
        if live is not None:
            _, _, live_gains = live
            check("the real attenuations are factors between 0 and 1",
                  all(0.0 <= g <= 1.0 for g in live_gains.values()),
                  {n: round(g, 4) for n, g in live_gains.items()})
    finally:
        K._endpoint_volume = saved


def main():
    for test in (test_pulse, test_silence_around_the_pulse,
                 test_pulse_bar, test_pulse_failure_clears_the_bar,
                 test_devices, test_the_measuring_tool_finds_the_default,
                 test_start_at_logon_says_what_really_happened,
                 test_what_a_missing_device_reports,
                 test_retry_after_a_failed_pulse, test_a_sleep_is_noticed,
                 test_windows_will_not_say_how_long_it_slept,
                 test_a_pause_runs_in_real_time,
                 test_the_engine_loop_does_its_job,
                 test_a_speaker_plugged_in_gets_the_pulse_at_once,
                 test_the_list_is_re_read_only_when_it_changes,
                 test_windows_not_naming_the_default_output_is_said_once,
                 test_the_window_does_not_wait_for_a_pulse,
                 test_a_pulse_to_several_outputs,
                 test_the_end_of_the_session_is_logged,
                 test_the_audio_library_can_come_back,
                 test_the_app_starts_without_the_audio_library,
                 test_lists_that_never_agree,
                 test_quitting_by_hand_is_told_from_a_crash,
                 test_the_task_brings_a_dead_app_back,
                 test_a_superfluous_start_costs_nothing,
                 test_an_app_the_installer_was_not_to_start,
                 test_tests_have_a_data_folder_of_their_own,
                 test_the_volume_correction,
                 test_one_endpoint_that_will_not_answer,
                 test_config_encoding, test_problems,
                 test_unhandled_errors_reach_the_log,
                 test_a_hard_crash_is_reported_by_the_next_start,
                 test_windows_crash_records_reach_the_log,
                 test_crash_lines_cannot_flood_the_log,
                 test_a_test_copy_cannot_pulse_or_touch_the_scheduler,
                 test_one_copy_per_data_folder,
                 test_config_template,
                 test_texts):
        test()
    print()
    if FAILED:
        print(f"{len(FAILED)} check(s) FAILED: {', '.join(FAILED)}")
        return 1
    print("all checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
