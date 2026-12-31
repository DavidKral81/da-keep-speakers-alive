# Changelog

Earlier versions are described in the notes of each
[release](https://github.com/DavidKral81/da-keep-speakers-alive/releases).

## 1.7.0 — unreleased

- The pulse no longer clicks on outputs where it did so every time: a second
  of silence now goes out before it and after it. Sending a pulse takes about
  2.5 s per output instead of 0.5 s, and the bar in the window shows all of it.
- A crash now leaves its trace in the log. An error nothing else caught —
  in the app, in one of its threads or in the window — is written with where
  it happened; an error in the window also shows in the window, and the app
  carries on.
- A crash below Python (a driver, the audio library) is reported at the next
  start: the stack the crashed run left in `crash-trace.txt`, and the record
  Windows keeps of the crash (last 14 days), each copied into the log once.
- Crash lines mask the user's profile folder and Windows account id. A trace
  the log could not take is kept aside as `crash-trace.1.txt`.
- At most 20 different unhandled errors are written per run, each block whole
  even when several threads fail at once. A test copy started with `--crash`
  sends no pulse on request and leaves the logon task alone.
- Looking for newly connected speakers no longer restarts the audio library
  every ten seconds, only when Windows reports a change. The library once
  crashed the app during such a restart.
- The repeats in the first minute start 15 s apart again; with the silence
  around the pulse it had become about 18 s.
- The window no longer freezes while an output takes long to open: it shows
  the last known list, and reloading the list waits for the pulse to end.
- Quitting lets a pulse finish on the output it is playing on instead of
  cutting it off; other selected outputs are skipped.
- With several speakers selected, reloading the list in the middle of a pulse
  can no longer send the rest of it to a different output.
- Signing out of Windows and shutting it down are written into the log as the
  end of the run, so they no longer look like a crash.
- Developers: the tests keep their settings and log out of the source folder
  (`DKSA_DATA_DIR`, read only when run from the sources), and
  `tests\test_crash.py` says NOT CHECKED where Windows records no crashes.
- Developers: `tests\test_crash.py` crashes a copy of the build every possible
  way and checks its log; `--crash` (only together with `--no-dialog` and
  `--quit-after`) is the switch it uses.
