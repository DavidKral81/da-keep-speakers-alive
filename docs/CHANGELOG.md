# Changelog

Earlier versions are described in the notes of each
[release](https://github.com/DavidKral81/da-keep-speakers-alive/releases).

## 1.7.0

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
- The log masks the user's profile folder and Windows account id. A trace
  the log could not take is kept aside as `crash-trace.1.txt`.
- At most 20 different unhandled errors are written per run, each block whole
  even when several threads fail at once. A test copy started with `--crash`
  sends no pulse on request and leaves the logon task alone.
- With "Start when I log in to Windows" on, an app that has crashed comes back
  within five minutes: the logon task now checks every five minutes that it is
  running. Until now it brought back only a copy the task itself had started,
  not one started by the installer or by hand. When the crash shows a message
  box, the app comes back once that is closed. An app you quit yourself stays
  off until you next sign in, and so does one you told the installer not to
  start. Installing this version updates the task.
- When the audio library fails to start — while Windows is still signing in,
  say — the app keeps trying and sends the pulse as soon as it succeeds. It
  used to stay silent until it was restarted, or not start at all.
- The app reserves about 40 MB of memory instead of several hundred.
- Looking for newly connected speakers no longer restarts the audio library
  every ten seconds, only when Windows reports a change. The library once
  crashed the app during such a restart. Where Windows and the library never
  agree on the outputs, that is written into the log once.
- The window no longer freezes while an output takes long to open: it shows
  the last known list, and reloading the list waits for the pulse to end, even
  when the window is closed meanwhile.
- Quitting lets a pulse finish on the output it is playing on instead of
  cutting it off; other selected outputs are skipped, and the log names them.
  Starting the app again at that moment waits for the old copy to end instead
  of answering that it is already running.
- With several speakers selected, reloading the list in the middle of a pulse
  can no longer send the rest of it to a different output.
- Signing out of Windows and shutting it down are written into the log as the
  end of the run, so they no longer look like a crash.
- Developers: the tests keep their settings and log out of the source folder
  (`DKSA_DATA_DIR`, read only when run from the sources), and
  `tests\test_crash.py` says NOT CHECKED where Windows records no crashes at all.
- Developers: `tests\test_crash.py` crashes a copy of the build every possible
  way and checks its log; `--crash` (only together with `--no-dialog` and
  `--quit-after`) is the switch it uses.
