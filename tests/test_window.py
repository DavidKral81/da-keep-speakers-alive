"""Drives the settings window through the branches a normal run never hits.

Switching the language, ticking a device, a pause that expires, closing the
window twice - all of it works or breaks in front of the user, and none of it
is covered by test_logic.py. The window is really created here (a Tk window
does flash up), only nothing is clicked by hand.

Run before every release:

    .venv\\Scripts\\python.exe tests\\test_window.py

    ... --break-it     deliberately re-introduces five bugs the app really
                       shipped with, to prove the checks for them can fail:
                       a pulse bar that never moves, a tray missing the
                       "partial" state, a tray label written out by hand
                       instead of translated, a card with a hole under it,
                       and a mouse wheel binding that piles up. The run has
                       to end with several FAILs and a non-zero exit code.

The settings file is saved and put back at the end, so a test run cannot
change what the app does afterwards.
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import tkinter as tk
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "windows"))

# Before the import - see test_logic.py.
TEST_DATA = Path(tempfile.gettempdir()) / "da-keep-speakers-alive-test-data"
TEST_DATA.mkdir(exist_ok=True)
(TEST_DATA / "config.json").unlink(missing_ok=True)
os.environ["DKSA_DATA_DIR"] = str(TEST_DATA)

import keep_alive as K                                  # noqa: E402

# Same as in test_logic.py. Driving the window turns every knob there is, and
# each turn is both a log line and a saved config.json - neither of which
# belongs to the app the user is running. The settings file matters most here:
# this test SAVES at the end, and with the app running that save would put its
# own starting snapshot back over whatever the user changed meanwhile.
#
# Redirected rather than switched off, so the writing path is still exercised -
# the last step reads both files back.
K.LOG_PATH = Path(tempfile.gettempdir()) / "da-keep-speakers-alive-test.log"
K.LOG_PATH.unlink(missing_ok=True)
K.CFG_PATH = Path(tempfile.gettempdir()) / "da-keep-speakers-alive-test.json"

BREAK_IT = "--break-it" in sys.argv
FAILED = []


def step(name, action):
    try:
        action()
        print(f"  ok    {name}")
    except Exception as error:
        FAILED.append(f"{name}: {error}")
        print(f"  FAIL  {name}: {error}")


# The whole app, from the sources, with an output that only pretends: play()
# takes the given number of seconds. Nothing makes a sound; an icon shows for
# a moment. A copy that hangs prints where each of its threads stands - counted
# from the moment it starts quitting, because a computer that is busy with
# something else can take a minute just to start it.
QUITTING = """
import faulthandler, sys, time
sys.path.insert(0, sys.argv.pop(1))
takes, waits = float(sys.argv.pop(1)), float(sys.argv.pop(1))
import keep_alive as K
K.already_running = lambda: False
real_outputs, refused = K.outputs, []
def outputs():
    if not refused:
        refused.append(1)
        raise OSError("pretended: no sound system yet")
    return real_outputs()
K.outputs = outputs
K.refresh_devices = lambda: True
K.targets = lambda devices=None: ([{"name": "Pretended", "index": 0,
                                    "samplerate": 48000, "channels": 2}], [])
def play(device, wave):
    K.log("play begins")
    time.sleep(takes)
    return 0.1, takes, 0.1
K.play = play
K.CFG.update(active=True, log=True)
if waits:
    K.ENGINE.QUIT_WAIT_S = waits
stop = K.ENGINE.stop.set
def quitting():
    faulthandler.dump_traceback_later(15, exit=True)
    stop()
K.ENGINE.stop.set = quitting
sys.exit(K.main())
"""


def quitting_during_a_pulse():
    """Both runs at once: a pulse that ends in time, and one that never does.

    Both also start while the list of outputs cannot be read yet, which must
    not keep the app from starting.
    """
    runs = []
    try:
        for name, takes, waits in (("ends", 5, 0), ("stuck", 60, 1)):
            folder = Path(tempfile.mkdtemp(prefix="dksa-quit-"))
            windows = Path(K.__file__).resolve().parent
            with open(folder / "errors.txt", "wb") as errors:
                runs.append((name, folder, subprocess.Popen(
                    [sys.executable, "-c", QUITTING, str(windows), str(takes),
                     str(waits), "--no-dialog", "--quit-after", "3"],
                    env=dict(os.environ, DKSA_DATA_DIR=str(folder)),
                    stderr=errors)))
        logs = {}
        for name, folder, process in runs:
            try:
                code = process.wait(timeout=150)
            except subprocess.TimeoutExpired:
                code = "still running after 150 s"
            log = folder / "keep_alive.log"
            logs[name] = [line.split("  ", 1)[-1] for line in
                          (log.read_text(encoding="utf-8").splitlines()
                           if log.exists() else [])]
            assert code == 0, "\n".join(
                [f"{name}: exit {code}", *logs[name],
                 (folder / "errors.txt").read_text(encoding="utf-8",
                                                   errors="replace")])
        for name, lines in logs.items():
            assert any("could not be read" in line for line in lines), \
                (name, lines)
            assert any("play begins" in line for line in lines), (name, lines)
            assert sum("Ended" in line for line in lines) == 1, (name, lines)
        ends, stuck = logs["ends"], logs["stuck"]
        assert "Ended." in ends[-1] and "Pulse" in ends[-2] \
            and "Pretended" in ends[-2], f"the pulse was cut off: {ends}"
        assert "without waiting" in stuck[-1], stuck
    finally:
        for _, folder, process in runs:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=10)
            shutil.rmtree(folder, ignore_errors=True)


def main():
    if BREAK_IT:
        # a bar that is told nothing and therefore never moves - exactly the
        # regression the check below exists for
        K.PulseBar.show = lambda self, done, span, error=None, partly=False: None
        # the tray as it once was: four states out of five, so
        # "partial" threw a KeyError and the icon froze for good
        K.COLORS.pop("partial", None)
        # one tray label written out by hand instead of looked up - the menu
        # still builds, still has functions for labels, and still opens; only
        # that one item is stuck in Czech for ever
        _tx = K.tx
        K.tx = lambda key, **kw: ("Ukončit aplikaci" if key == "tray_quit"
                                  else _tx(key, **kw))
        # a card with a hole under it - what the grid layout did,
        # when a short card left the height of the taller one
        # beside it as empty space
        _relayout = K.Settings._relayout

        def gappy(self, event=None):
            _relayout(self, event)
            if self.cards:
                self.cards[0].pack_configure(pady=(0, 200))
        K.Settings._relayout = gappy
    saved_config = json.dumps(dict(K.CFG))
    # Every check that asks the engine for its state would otherwise depend on
    # the user's own main switch: state() answers "off" before it looks at
    # anything else, so with "Keep the speakers awake" unticked the pause step
    # below fails for a reason that has nothing to do with the window.
    K.CFG["active"] = True
    root = tk.Tk()
    root.withdraw()
    settings = K.Settings(root)
    tray = K.TrayIcon(root, settings)      # built, but never run()
    settings.tray = tray

    def run():
        print("window")
        step("opens", settings.open)

        name = "Reproduktory (Realtek(R) Audio)"

        def tick_device():
            settings._toggle_device(name)
            assert name in K.CFG["devices"], K.CFG["devices"]
            settings._toggle_device(name)
            assert name not in K.CFG["devices"], K.CFG["devices"]
        step("a device can be ticked and unticked", tick_device)

        def pause():
            settings._pause(15)
            assert K.ENGINE.state() == "paused", K.ENGINE.state()
            root.update()
            assert "ozastav" in settings.status_line["text"] \
                or "aused" in settings.status_line["text"], \
                settings.status_line["text"]
            assert K.ENGINE.due_in() is None
        step("a pause stops the countdown and shows itself", pause)

        def pause_expires():
            # the label must not go on claiming a pause that has run out
            K.ENGINE.paused_until = 0.0
            root.update()
            settings._refresh_status()
            assert settings.pause_var.get() == K.tx("opt_not_paused"), \
                settings.pause_var.get()
        step("an expired pause resets the drop-down", pause_expires)

        def warn():
            settings._set("freq_hz", 5)
            settings._set("duration_s", 0.2, warn=True)
            assert settings.warn_label["text"], "no warning about a short pulse"
            settings._set("freq_hz", 20)
            settings._set("duration_s", 0.4, warn=True)
            assert not settings.warn_label["text"], settings.warn_label["text"]
        step("a pulse shorter than two periods is called out", warn)

        def language():
            settings._change_language("en")
            root.update()
            time.sleep(0.3)
            assert settings.win is not None and settings.win.winfo_exists(), \
                "the window did not survive the switch"
            assert "peakers" in settings.status_line["text"], \
                settings.status_line["text"]
            settings._change_language("cs")
            root.update()
            assert "eproduktory" in settings.status_line["text"], \
                settings.status_line["text"]
        step("the language can be switched with the window open", language)

        def one_notch():
            settings.win.geometry("700x420")
            root.update()
            time.sleep(0.4)
            settings.canvas.yview_moveto(0.0)
            root.update()
            before = settings.canvas.yview()[0]
            settings.win.event_generate("<MouseWheel>", delta=-120, x=200, y=200)
            root.update()
            return settings.canvas.yview()[0] - before

        def wheel():
            # The bug this guards against: a bind_all binding outlives the
            # window it was made for, so every reopening adds another handler
            # and one notch scrolls two lines, then three. Compared as a ratio,
            # so it does not depend on how tall one line is.
            first = one_notch()
            for _ in range(2):
                settings.close()
                settings.open()
                if BREAK_IT:
                    settings.canvas.bind_all("<MouseWheel>", settings._wheel,
                                             add="+")
            third = one_notch()
            assert first > 0, "the wheel does not scroll at all"
            assert abs(third - first) <= 0.2 * first, \
                f"one notch grew from {first:.4f} to {third:.4f}"
        step("the wheel scrolls the same after reopening", wheel)

        step("a pulse can be requested", settings._pulse_now)

        def pulse_bar():
            # The pulse is inaudible on purpose, so this bar is the only sign
            # the button gives that anything happened. The playing is faked
            # here - the engine thread is not running in the test, so nothing
            # makes a sound and the numbers are exact.
            settings._pulse_now()
            assert settings.anim is not None, "the bar is not being animated"
            assert len(settings.bars) == 2, f"{len(settings.bars)} bars"
            K.ENGINE.playing_from = time.monotonic() - 1.0
            K.ENGINE.playing_span = 2.0
            settings._animate()
            root.update()
            for bar in settings.bars:
                fraction, caption, _ = bar.shown
                assert 0.3 < fraction < 0.7, fraction
                assert "2,0" in caption or "2.0" in caption, caption

            # and once the pulse is over the loop has to stop by itself,
            # otherwise it would redraw 25 times a second all day
            K.ENGINE.playing_from = K.ENGINE.playing_span = 0.0
            settings.bar_full_until = settings.bar_wait_until = 0.0
            settings._animate()
            root.update()
            for bar in settings.bars:
                assert bar.shown[0] == 0.0 and bar.shown[1] == "", bar.shown
            assert settings.anim is None, "the animation runs on for nothing"
        step("the pulse bar fills and then stops on its own", pulse_bar)

        def bar_speaks_up_when_nothing_played():
            """A pulse with nowhere to go must still be visible.

            With no device ticked - or every ticked device unplugged - the
            pulse takes zero seconds, so the bar had nothing to draw and said
            nothing at all: three seconds of blank and then an empty track.
            The pulse is inaudible by design, so that is a button which does
            nothing whatsoever as far as the user can tell, and both manuals
            promise this bar turns red instead.
            """
            saved_items, saved_partly = list(K.ENGINE.error_items), K.ENGINE.partly
            saved_count = K.ENGINE.count
            try:
                settings._start_bar(3.0)            # asked for, not begun yet
                # what a pulse with nothing to play on leaves behind
                K.ENGINE.playing_from = K.ENGINE.playing_span = 0.0
                K.ENGINE.error_items = [("err_no_device", {})]
                K.ENGINE.partly = False
                K.ENGINE.count = saved_count + 1
                settings._animate()
                root.update()
                for bar in settings.bars:
                    fraction, caption, colour = bar.shown
                    assert caption, "the bar says nothing about a failed pulse"
                    assert colour == K.STATE_COLOUR["error"], colour
            finally:
                K.ENGINE.error_items, K.ENGINE.partly = saved_items, saved_partly
                K.ENGINE.count = saved_count
                settings.bar_full_until = settings.bar_wait_until = 0.0
                if settings.anim is not None:
                    settings.win.after_cancel(settings.anim)
                    settings.anim = None
        step("a pulse that played nothing still shows on the bar",
             bar_speaks_up_when_nothing_played)

        def tray_pulse():
            # a pulse asked for from the tray menu is the same pulse, so the
            # window's bar has to show it as well
            tray._after_pulse()
            assert settings.anim is not None, "a tray pulse never reaches the bar"
            settings.win.after_cancel(settings.anim)    # leave nothing running
            settings.anim = None
        step("a pulse from the tray shows on the bar too", tray_pulse)

        def tray_menu_follows_the_language():
            """The menu is built ONCE - it has to follow a language switch.

            Its labels are functions so that pystray asks for them each time
            the menu is opened. But "is the label a function?" tests nothing:
            pystray wraps a hard-coded string into a function just the same
            (measured - callable() on the raw attribute of an item
            made from a plain string is True as well). The only question worth
            asking is the behaviour: does the SAME menu say something else
            afterwards?

            Nothing else covers this. The menu is a pile of lambdas that is
            only visible on a right click, so a half-translated one would sit
            there unnoticed.
            """
            def labels():
                out = []
                for item in tray.icon.menu:
                    if item is K.pystray.Menu.SEPARATOR:
                        continue        # '- - - -' in every language
                    out.append(item.text)
                    out += [sub.text for sub in (item.submenu or [])]
                return out

            was = K.texts.language()
            try:
                K.texts.set_language("cs")
                czech = labels()
                K.texts.set_language("en")
                english = labels()
                assert czech, "the menu has no labels at all"
                assert len(czech) == len(english), \
                    f"{len(czech)} items in Czech, {len(english)} in English"
                # every one of them, not just the first: a menu where one item
                # stayed behind is exactly what this exists to catch
                stuck = [c for c, e in zip(czech, english) if c == e]
                assert not stuck, f"stayed in the old language: {stuck}"
            finally:
                K.texts.set_language(was)
        step("the tray menu follows a language switch",
             tray_menu_follows_the_language)
        step("the tray survives having no running icon", tray.refresh)

        def tray_every_state():
            """Every state ENGINE.state() can return, through the tray.

            The engine thread never runs in this test, so on its own the tray
            only ever sees "ok" - which is how a missing "partial" entry got
            past both test files and froze the icon for good in exactly the
            case reported from real use (the default output played, while
            another picked output was unplugged).
            """
            was = (list(K.ENGINE.error_items), K.ENGINE.partly, dict(K.CFG))
            try:
                # Mechanical, so a SIXTH state added one day cannot be put in
                # one table and forgotten in the other. A hand-written list
                # only ever covers what somebody remembered to write down.
                assert set(K.COLORS) == set(K.STATE_COLOUR), (
                    "the two colour tables disagree: "
                    f"{set(K.COLORS) ^ set(K.STATE_COLOUR)}")
                for want, error, partly, active in [
                        ("ok", [], False, True),
                        ("partial", [("err_play", {"name": "S", "error": "x"})],
                         True, True),
                        ("error", [("err_play", {"name": "S", "error": "x"})],
                         False, True),
                        ("off", [], False, False)]:
                    K.ENGINE.error_items, K.ENGINE.partly = error, partly
                    K.CFG["active"] = active
                    assert K.ENGINE.state() == want, K.ENGINE.state()
                    tray._signature = None          # force a real repaint
                    tray.refresh()
                    # refresh() only records the state once the repaint really
                    # went through, so this covers the tooltip AND the icon:
                    # a key missing from either table leaves it unchanged.
                    assert tray.state == want, f"{want} never reached the tray"

                # "paused" is not an error state, so it needs its own lever -
                # and it was the state the loop above could never produce.
                K.ENGINE.error_items, K.ENGINE.partly = [], False
                K.CFG["active"] = True
                K.ENGINE.pause(15)
                assert K.ENGINE.state() == "paused", K.ENGINE.state()
                tray._signature = None
                tray.refresh()
                assert tray.state == "paused", "paused never reached the tray"
            finally:
                K.ENGINE.pause(0)
                K.ENGINE.error_items, K.ENGINE.partly = was[0], was[1]
                K.CFG["active"] = was[2].get("active", True)
        step("the tray copes with every state, not just 'ok'", tray_every_state)
        step("the device list can be reloaded", settings._rescan)

        def reload_during_a_pulse():
            # The engine holds the outputs for as long as a pulse takes, and
            # opening one has been seen to take minutes. The window must stay
            # alive through it and still do what was asked afterwards.
            real, reloaded = K.refresh_devices, []
            taken, let_go = threading.Event(), threading.Event()

            def hold():
                with K.AUDIO_LOCK:
                    taken.set()
                    let_go.wait(20)
            other = threading.Thread(target=hold, daemon=True)
            K.refresh_devices = lambda: reloaded.append(1) or real()
            try:
                other.start()
                assert taken.wait(5)
                started = time.monotonic()
                settings._rescan()
                settings._rescan()                      # an impatient click
                settings._fill_devices()
                took = time.monotonic() - started
                assert took < 1.5, f"the window stood still for {took:.1f} s"
                assert not reloaded, "re-read under a pulse"
                let_go.set()
                other.join(5)
                until = time.monotonic() + 3
                while time.monotonic() < until:
                    root.update()
                    time.sleep(0.02)
                assert reloaded == [1], f"re-read {len(reloaded)} times"
            finally:
                let_go.set()
                K.refresh_devices = real
        step("reloading during a pulse waits without freezing the window",
             reload_during_a_pulse)

        def reload_outlives_the_window():
            # Asked for during a pulse, and the window closed - or rebuilt in
            # another language - before the pulse was over.
            real, reloaded = K.refresh_devices, []
            K.refresh_devices = lambda: reloaded.append(1) or real()

            def let_it_run(seconds):
                until = time.monotonic() + seconds
                while time.monotonic() < until:
                    root.update()
                    time.sleep(0.02)
            try:
                for name, meanwhile in (
                        ("closed", settings.close),
                        ("language", lambda: settings._change_language(
                            "en" if K.texts.language() == "cs" else "cs"))):
                    reloaded.clear()
                    settings.open()
                    taken, let_go = threading.Event(), threading.Event()

                    def hold():
                        with K.AUDIO_LOCK:
                            taken.set()
                            let_go.wait(20)
                    other = threading.Thread(target=hold, daemon=True)
                    other.start()
                    assert taken.wait(5)
                    settings._rescan()
                    meanwhile()
                    let_go.set()
                    other.join(5)
                    let_it_run(1.5)
                    assert reloaded == [1], \
                        f"{name}: re-read {len(reloaded)} times"
            finally:
                K.refresh_devices = real
                settings.open()
                if K.texts.language() != "cs":
                    settings._change_language("cs")
        step("the list is reloaded even when the window is closed meanwhile",
             reload_outlives_the_window)
        step("quitting lets the pulse finish, but not for ever",
             quitting_during_a_pulse)

        def texts_in_the_window():
            """Every label the window really carries, with its position."""
            found = []

            def walk(widget):
                for child in widget.winfo_children():
                    try:
                        text = child.cget("text")
                    except (tk.TclError, TypeError):
                        text = ""
                    if text:
                        found.append((child.winfo_rooty(), str(text)))
                    walk(child)
            walk(settings.win)
            return found

        def signal_card_in_order():
            """Frequency, length, volume - and the switch under the volume.

            The order is a decision, not a coincidence: the correction switch
            explains what the volume above it does, and a checkbox sitting
            under a drop-down it has nothing to do with reads as if it
            belonged to that one. Read off the built window rather than the
            source, so moving a line without meaning to shows up here.
            """
            wanted = [K.tx("lbl_freq"), K.tx("lbl_duration"), K.tx("lbl_amp"),
                      K.tx("sw_amp_correction")]
            placed = [(y, text) for y, text in texts_in_the_window()
                      if text in wanted]
            order = [text for _, text in sorted(placed)]
            assert order == wanted, order
            # and the explanation under it, or the switch is a riddle
            assert any(K.tx("sw_amp_correction_desc") in text
                       for _, text in texts_in_the_window()), \
                "the correction switch has no explanation under it"
        step("the signal card reads frequency, length, volume",
             signal_card_in_order)

        def the_repeat_switch():
            """The switch that repeats the pulse after a wake-up.

            Checked on the built window: that it is there once, under the
            interval it belongs to, that its label carries the engine's spacing
            rather than a figure written into the text, that it has its
            explanation, and that a click reaches the settings file - a switch
            that redraws its mark and saves nothing looks exactly like one
            that works.
            """
            rows = []

            def walk(widget):
                for child in widget.winfo_children():
                    if getattr(child, "key", None) == "repeat_after_wake":
                        rows.append(child)
                    walk(child)
            walk(settings.win)
            assert len(rows) == 1, f"{len(rows)} repeat switches"
            row = rows[0]
            label = [child["text"] for child in row.winfo_children()
                     if isinstance(child, tk.Label)]
            wanted = K.tx("sw_wake_repeat", s=K.Engine.FOLLOW_UP_S)
            assert label == [wanted], label
            interval = [y for y, text in texts_in_the_window()
                        if text == K.tx("lbl_interval")]
            assert interval and row.winfo_rooty() > interval[0], \
                (interval, row.winfo_rooty())
            assert any(K.tx("sw_wake_repeat_desc") in text
                       for _, text in texts_in_the_window()), \
                "the repeat switch has no explanation under it"
            was = bool(K.CFG.get("repeat_after_wake", True))
            try:
                row.event_generate("<Button-1>")
                root.update()
                saved = json.loads(K.CFG_PATH.read_text(encoding="utf-8"))
                assert K.CFG.get("repeat_after_wake") is (not was), \
                    K.CFG.get("repeat_after_wake")
                assert saved.get("repeat_after_wake") is (not was), \
                    saved.get("repeat_after_wake")
                assert row.on is (not was), row.on
            finally:
                if bool(K.CFG.get("repeat_after_wake", True)) is not was:
                    row.event_generate("<Button-1>")
                    root.update()
        step("the repeat switch is there, says its spacing and saves",
             the_repeat_switch)

        def the_log_can_be_opened():
            """The link at the foot of the window - both ways it can go.

            A link that quietly does nothing is the worst outcome here, and it
            is the likely one: a --windowed build has no console, so an
            exception from os.startfile would vanish without trace. Windows is
            stood in for, so no editor opens during a test run.
            """
            saved_start = K.os.startfile
            saved_problems = list(K.PROBLEMS)
            try:
                asked = []
                K.os.startfile = lambda path: asked.append(path)
                settings._open_log()
                assert asked == [K.LOG_PATH], asked

                def refuses(path):
                    raise OSError("pretend the log is not there yet")
                K.os.startfile = refuses
                settings._open_log()
                root.update()
                assert any(key == "warn_log_open" for key, _ in K.PROBLEMS), \
                    K.PROBLEMS
                assert K.tx("warn_log_open", path="x", error="y")[:20] and \
                    settings.problem_label["text"], \
                    "a log that will not open is never mentioned to the user"
            finally:
                K.os.startfile = saved_start
                K.PROBLEMS[:] = saved_problems
                settings._refresh_status()
        step("the log opens, and says so when it cannot",
             the_log_can_be_opened)

        def a_collision_is_in_the_window():
            """Two outputs under one key switch the volume correction off for
            a device. That is drawn from the engine's own record of it, not
            from PROBLEMS - so it has to reach the window without anyone
            putting it there."""
            name = "Speakers (7 - Example USB Audio Device)"
            saved = dict(K._collided_endpoints)
            try:
                K._collided_endpoints.clear()
                K._collided_endpoints[K._plain(name)] = name
                settings._refresh_status()
                root.update()
                assert name in settings.problem_label["text"], \
                    settings.problem_label["text"]
            finally:
                K._collided_endpoints.clear()
                K._collided_endpoints.update(saved)
                settings._refresh_status()
        step("a collision of two outputs shows in the window",
             a_collision_is_in_the_window)

        def a_callback_error_shows_in_the_window():
            """An error in a real Tk callback reaches the window, in the
            window's language - through Tk's own error path, not a stand-in.
            Tk alone would print it to sys.stderr, which the packaged build
            does not have."""
            saved_hooks = K.sys.excepthook, K.threading.excepthook
            saved_report = root.report_callback_exception
            saved_problems = list(K.PROBLEMS)
            try:
                K.PROBLEMS.clear()
                K.install_crash_hooks(root)
                root.after(0, lambda: 1 / 0)
                root.update()
                settings._refresh_status()
                root.update()
                expected = K.tx("warn_tk",
                                error="ZeroDivisionError: division by zero")
                assert expected in settings.problem_label["text"], \
                    settings.problem_label["text"]
            finally:
                K.sys.excepthook, K.threading.excepthook = saved_hooks
                root.report_callback_exception = saved_report
                K.PROBLEMS[:] = saved_problems
                settings._refresh_status()
        step("an error in a window callback shows in the window",
             a_callback_error_shows_in_the_window)

        def every_link_leads_somewhere():
            """All four links at the foot, and each one really opens something.

            Checking that the labels are on screen is not enough: a link whose
            handler opens nothing looks exactly like one that works, because
            the pulse of a click is invisible. So each is called with Windows
            stood in for, and what it was asked to open is inspected.

            The manual matters most. It is found by pattern in three folders,
            and the packaged build puts it somewhere else than a run from
            source does - so a link that works here can still be dead in the
            installed copy. What is checked is that a real, existing file was
            opened, not merely that something was.
            """
            saved_start = K.os.startfile
            try:
                opened = []
                K.os.startfile = lambda path: opened.append(str(path))

                for label, action in (
                        (K.tx("link_manual"), settings._open_manual),
                        (K.tx("link_log"), settings._open_log),
                        (K.tx("link_project"), settings._open_project),
                        (K.tx("link_updates"), settings._open_releases)):
                    opened.clear()
                    action()
                    assert opened, f'"{label}" opened nothing at all'

                opened.clear()
                settings._open_manual()
                target = Path(opened[0])
                assert target.exists() and target.suffix == ".txt", \
                    f"the manual link opened {target}, which is not a manual"

                # English window -> English manual. Falling back to Czech is
                # deliberate, but only when the English one is missing.
                was = K.texts.language()
                try:
                    K.texts.set_language("en")
                    opened.clear()
                    settings._open_manual()
                    assert "READ" in Path(opened[0]).name.upper(), \
                        f"English window opened {Path(opened[0]).name}"
                    K.texts.set_language("cs")
                    opened.clear()
                    settings._open_manual()
                    assert "CTI" in Path(opened[0]).name.upper(), \
                        f"Czech window opened {Path(opened[0]).name}"
                finally:
                    K.texts.set_language(was)

                opened.clear()
                settings._open_releases()
                assert opened[0].startswith(K.PROJECT_URL) \
                    and "releases" in opened[0], opened[0]
            finally:
                K.os.startfile = saved_start
        step("every link at the foot opens what it promises",
             every_link_leads_somewhere)

        def a_refused_link_says_so_and_then_stops_saying_it():
            """EVERY link has to report a refusal - and take it back later.

            Only the log link used to handle it, so the other three could be
            clicked and do nothing whatsoever, in a build with no console for
            the exception to land in.

            The second half matters just as much: opening a link is a one-off
            action, not a lasting condition. One failed click must not leave
            an amber line in the window for the rest of the session, when
            clicking again works perfectly well.
            """
            saved_start = K.os.startfile
            saved_problems = list(K.PROBLEMS)
            try:
                def refuses(path):
                    raise OSError("pretend Windows will not open this")

                for label, action in (
                        (K.tx("link_manual"), settings._open_manual),
                        (K.tx("link_log"), settings._open_log),
                        (K.tx("link_project"), settings._open_project),
                        (K.tx("link_updates"), settings._open_releases)):
                    K.PROBLEMS.clear()
                    K.os.startfile = refuses
                    action()
                    root.update()
                    assert K.PROBLEMS, f'"{label}" failed in silence'
                    assert settings.problem_label["text"], \
                        f'"{label}" failed without a word in the window'

                    # and now it works again - the warning has to go
                    K.os.startfile = lambda path: None
                    action()
                    root.update()
                    assert not K.PROBLEMS, \
                        f'"{label}" kept complaining after it worked: {K.PROBLEMS}'
                    assert not settings.problem_label["text"], \
                        f'"{label}" left its warning on screen'
            finally:
                K.os.startfile = saved_start
                K.PROBLEMS[:] = saved_problems
                settings._refresh_status()
        step("a link that will not open says so, and takes it back",
             a_refused_link_says_so_and_then_stops_saying_it)

        def two_columns_without_gaps():
            """Wide window: the cards must sit right under one another.

            The cards used to be placed in a grid, and a grid row
            is as tall as the TALLER of its two cards - a short card left
            some two hundred pixels of empty space under itself while the
            tall one beside it filled the row. Measured, not eyeballed:
            preview.py is for looking, this is for catching a return of it.
            """
            was = settings.win.geometry()
            try:
                settings.win.geometry(f"{2 * K.Settings.CARD_WIDTH + 140}x900")
                # update(), not update_idletasks(): the canvas only learns its
                # new width once the resize has actually been handled, and
                # _relayout reads that width to decide on the second column
                settings.win.update()
                settings._relayout()
                settings.win.update()
                assert settings.columns == 2, f"{settings.columns} column(s)"
                for column in settings.column_frames:
                    inside = [c for c in settings.cards if c.master is column]
                    assert inside, "a column with no cards in it"
                    for above, below in zip(inside, inside[1:]):
                        gap = below.winfo_y() - (above.winfo_y()
                                                 + above.winfo_height())
                        assert gap <= 20, f"{gap} px of empty space under a card"
            finally:
                settings.win.geometry(was)
                settings.win.update_idletasks()
                settings._relayout()
        step("the cards stack tight in two columns", two_columns_without_gaps)

        def closes():
            settings._pulse_now()               # with the animation running
            assert settings.anim is not None
            settings.close()
            assert settings.anim is None, "a callback outlived the window"
        step("closes, and the animation with it", closes)
        step("closing twice is harmless", settings.close)

        def wrote_elsewhere():
            # Both halves matter for each file: it really was written (so the
            # writing path is covered) and it is not the file belonging to the
            # app the user has running.
            written = (K.LOG_PATH.read_text(encoding="utf-8")
                       if K.LOG_PATH.exists() else "")
            assert "Setting" in written, f"nothing logged to {K.LOG_PATH}"
            assert K.LOG_PATH != K.DATA / "keep_alive.log", str(K.LOG_PATH)
            assert K.CFG_PATH.exists(), f"nothing saved to {K.CFG_PATH}"
            assert K.CFG_PATH != K.DATA / "config.json", str(K.CFG_PATH)
        step("the run wrote its log and settings into its own files",
             wrote_elsewhere)
        root.destroy()

    root.after(600, run)
    root.mainloop()

    # put the settings back exactly as they were
    K.CFG.clear()
    K.CFG.update(json.loads(saved_config))
    K.save_cfg(K.CFG)
    K.texts.set_language(K.CFG.get("language", "cs"))

    print()
    if FAILED:
        print(f"{len(FAILED)} check(s) FAILED:")
        for problem in FAILED:
            print(f"  {problem}")
        return 1
    print("all checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
