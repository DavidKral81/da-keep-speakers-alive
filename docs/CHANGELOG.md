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
- Developers: `tests\test_crash.py` crashes a copy of the build every possible
  way and checks its log; `--crash` (only together with `--no-dialog` and
  `--quit-after`) is the switch it uses.
