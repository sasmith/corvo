# The in-app lesson player

`src/corvo/data/web/player.js` (wired up by `app.js`; the bar is `#player` in `index.html`).
It came back after e4fad17 dropped "Play here" for podcast apps, because only an in-app
player knows what was really heard: heard pacing, new lessons and flashcards all wait on
**Listened**, and learners forget to tap it. The podcast subscribe links stay.

## What it does

- **Play** on every lesson row, and a bar at the bottom while a lesson is loaded: title,
  time, a position slider, speed (0.8×, 1×, 1.2×; remembered on the device), ±15 s, and
  **Auto-play next** (off by default; plays the earliest lesson not yet Listened).
- **Lock screen / Control Center / AirPods** through the Media Session API: title, course,
  the Corvo icon as artwork, play/pause, ±15 s, scrubbing (`seekto`), position state.
  `navigator.audioSession.type = "playback"` where Safari has it (iOS 17+).
- **Resume** where you stopped, per lesson, on any device: the page keeps positions in
  localStorage (`corvo-positions:<course>`) and sends changes to
  `POST /courses/<c>/positions` on pause, every 30 s while playing, and when the app is
  put away; `GET` merges them back in on open (`positions.py`:
  `courses/<c>/web/positions.json`). The newest position wins; a finished lesson starts
  from the top. The bar comes back paused on the last lesson when the app is reopened.
- **Auto-Listened**: once **80% of the lesson has been played** it's marked Listened with
  the same API as the button (`POST .../heard`), and a toast offers **Undo**. "Played"
  is the union of the stretches actually heard (`played` ranges), counted only for
  forward movement the wall clock allows at the current speed: skipping, dragging the
  slider or seeking from the lock screen adds nothing, and hearing a part twice counts
  once. Undo, or unmarking the lesson by hand, stops it being marked automatically again
  (`no_auto`, synced too). The manual button is unchanged.
- **Offline**: the service worker keeps the lesson playing plus the next two not yet
  Listened (`corvo-lessons-v1:<course>`, ~8 MB each), drops the rest (so heard ones go),
  and stops downloading when storage is over 80% of the quota. A downloaded lesson is
  served from the cache (Range requests included); others stream as before.
- **Feedback**: the 💬 form's "At about" is filled from the player when it has that
  lesson (`<audio data-lesson="<id>">`).

## iOS: what to expect compared with Downcast

Tested in WebKit (Playwright, iPhone 13 viewport) and in node: play, speed, ±15 s,
auto-Listened at 80% with Undo, skip-ahead not counting, resume from another device,
auto-play next across the end of a lesson, and playing a downloaded lesson offline.
**Lock-screen, background and AirPods behaviour has not been tried on a real iPhone**;
the points below are what WebKit and others report, and how the player works around them.

- **Background playback works, within limits.** An `<audio>` element started by a tap
  keeps playing when the screen locks or you switch apps, with lock-screen controls.
  iOS suspends the app once nothing is playing, and if it is force-quit (swiped away)
  playback stops, like any app.
- **The end of a lesson in the background.** When a track ends naturally, iOS closes a
  web app's audio session and won't reopen it from the background, so the next lesson
  would sit paused on the lock screen. With Auto-play next on, the player loops the
  audio so it never "ends" and switches lessons at the wrap (the trick from
  dev.to/amsyeung). If iOS changes this, the next lesson may wait for a tap.
- **JavaScript sleeps while locked.** Timers and events can be paused while the audio
  plays on. The 80% count copes (a long gap still counts if the clock covers it), but
  the Listened mark, its toast and position saves may happen only when the app is next
  in front. The server always gets them eventually.
- **Lock-screen buttons.** iOS draws its own skip buttons; the glyph may say 10 while
  the player always skips 15 s. Previous/next track aren't set (that would replace the
  skip buttons), so an AirPods double-tap ("next track") may do nothing; play/pause works.
- **Interruptions.** After a call or Siri, a web app usually stays paused; tap play.
  Downcast resumes on its own.
- **Downloads.** The service worker only downloads while the app is open (online), so a
  lesson published while the phone is in your pocket isn't offline until you've opened
  Corvo. Downcast downloads in the background. iOS may also clear a web app's caches
  under storage pressure; the lesson then streams.
- **Silent switch.** `<audio>` plays with the silent switch on; playing a lesson stops
  other apps' audio, as a podcast app does.
- **No CarPlay, no sleep timer, no chapters.** Downcast has them.
