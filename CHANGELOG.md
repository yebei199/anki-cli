# Changelog

## Unreleased

* Undo markers: `scheduling.answer`, `cards.setSuspended`, `cards.setFlags` and
  `cards.bury` return the undo step they made when asked (`undoMark: true`), and
  `collection.undo` takes `expect` to undo only that step, both atomically with the call.
  See docs/methods.md, "Undo markers".
* `decks.getLimits` and `decks.setLimits`: a deck's own new/review limits, permanent or for
  today only, as in Anki's deck options. With `day`, a write meant for another day is refused.
* `decks.reviewable`: the learning and review cards a deck hands out now, with the daily limits
  applied, and how many are overdue, read for any deck without selecting it; with `fetchLimit`,
  the next of them in the order the current deck's queue hands them out.
* `scheduling.record`: an answer given earlier, recorded once under the time it was given and
  scheduled as if it had come in then, with `scheduling.snapshot` and `scheduling.retract` to take
  it back. See docs/methods.md, "Late answers".
* `decks.handOut`: `decks.reviewable` with its cards for several decks at once, without selecting
  any of them.
* Anki's own pages: `serve` now serves the Statistics screen, Deck Options (with FSRS
  optimize/simulate), Card Info and Congrats exactly as Anki Desktop shows them, under
  `[/profiles/<name>]/pages/`. The pages are taken from the `aqt` wheel matching the
  installed `anki` (downloaded once and checksum-verified, or `anki-cli pages install
  --wheel …` offline); no Qt needed.
* `anki-cli tui`: a full-screen terminal app (optional extra `ankicli[tui]`, built on
  Textual). It has a deck tree, a reviewer with audio and undo, a browser with preview,
  an add/edit note form, statistics with a review heatmap and due forecast, sync with
  login and the full-sync choice, and profiles. It works on a local collection or against
  a server.
* `scheduling.answer` accepts a learning card's prediction token until the card or the
  outcome of a rating changes. The token used to include the seconds since the last
  review, so it went stale within a second and such a card could not be answered.
* The CLI no longer crashes on consoles with a legacy code page (Windows cp1252).
* The legacy `sync` action now fails when media sync fails or doesn't finish in time,
  like AnkiConnect, instead of returning success with media left unsynced.
* The CLI no longer probes `127.0.0.1:8765` for a server: it uses a server only when
  `--url` or `ANKICLI_URL` names one, and otherwise opens the collection. Port 8765 is
  also AnkiConnect's, and a server found there may hold a different collection.
* `serve` accepts a listening socket from systemd socket activation, and `--idle-exit
  SECONDS` (`ANKICLI_IDLE_EXIT`) exits after that long without a request, never during one.
* Automatic backups (`--backup-minutes`) create the backups folder: until a manual backup
  had made it, every automatic backup failed with "No such file or directory".

## 0.1.0 — 2026-10-26

First release.

* AnkiConnect legacy protocol: all 122 actions, with AnkiConnect's parameter coercion,
  result shapes and error strings (verified with AnkiConnect's own test suite).
* AnkiConnect API v1 (JSON-RPC 2.0): all 95 methods, schema-conformant results,
  cursors, state tokens, batches, notifications and operations.
* 61 extension methods: sync (login, normal and full sync, media), backups and
  `.colpkg` restore/export, deck tree, filtered decks, Custom Study, FSRS optimizer and
  simulator, card info, bury/reposition, CSV import/export, empty cards, media check,
  undo/redo, config, preferences, profiles, headless reviewer, browser and editors.
* Multiple collections per server (`/profiles/<name>/`), one worker thread each.
* CLI: serve, call, decks, deck, add, find, show, study, import, export, sync, stats,
  check, backup, profiles, info.
* HTTP/1.1 keep-alive with TCP_NODELAY; media over `GET /media/<file>` with ranges.
* Docker image, systemd unit, CI on Linux/macOS/Windows.
