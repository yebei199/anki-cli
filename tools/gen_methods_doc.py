"""Generate docs/methods.md from the method registry (python tools/gen_methods_doc.py)."""
from __future__ import annotations

import inspect
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from ankicli import legacy, params  # noqa: E402
from ankicli.methods import METHODS  # noqa: E402
from ankicli.services import Services  # noqa: E402


def properties(validator) -> dict | None:
    for cell in validator.__closure__ or ():
        value = cell.cell_contents
        if isinstance(value, dict) and all(isinstance(v, tuple) and len(v) == 2 for v in value.values()):
            return value
    return None


def describe(validator) -> str:
    props = properties(validator)
    if props is None:
        return ""
    parts = []
    for name, (_, default) in props.items():
        if name == "session":
            continue
        if default is params.MISSING:
            parts.append(f"`{name}`")
        elif default is params.OPTIONAL:
            parts.append(f"`{name}?`")
        else:
            shown = default() if callable(default) else default
            parts.append(f"`{name}={shown!r}`".replace("'", '"'))
    return ", ".join(parts)


def summary(name: str) -> str:
    method = METHODS[name]
    if method.summary:
        return method.summary
    handler = getattr(Services, name.replace(".", "_"), None)
    doc = inspect.getdoc(handler) if handler else None
    return (doc or "").split("\n\n")[0].replace("\n", " ")


def table(names: list[str]) -> list[str]:
    lines = ["| Method | Parameters | Kind | Notes |", "|---|---|---|---|"]
    for name in names:
        method = METHODS[name]
        kind = method.effect + (" · operation" if method.completion == "operation" else "")
        lines.append(f"| `{name}` | {describe(method.validate)} | {kind} | {summary(name)} |")
    return lines


UNDO_MARKERS = [
    "## Undo markers", "",
    "Anki's undo stack belongs to the whole collection, so a client that wants to undo *its own* step "
    "must not undo whatever another client wrote since. A mark names a step: "
    "`{\"label\": \"Set Flag\", \"modifiedAt\": \"2026-12-04T05:42:28.866Z\"}`, the label of the top "
    "undo entry and the collection's modification time. Undoing a step restores the time from before it, "
    "so after one step is undone the next mark matches the new top.", "",
    "* `scheduling.answer`, `cards.setSuspended`, `cards.setFlags` and `cards.bury` take `undoMark: true` "
    "and then add `undoMark` to their result (per item for the bulk methods, where each changed card is its "
    "own step; `cards.bury` is one step). It is `null` when the call changed nothing. Without the parameter "
    "the results are exactly Anki-Connect's.",
    "* `collection.undo` takes `expect`, a mark, and undoes only if the top step matches it; otherwise it "
    "fails with `conflict` and `data.details` holds the current top as a mark (`label` is `null` when there "
    "is nothing to undo).", "",
    "Both run in the same collection task as the write or the undo, so no other client's call can come "
    "between the step and its mark, or between the check and the undo. Two requests "
    "(a write, then `collection.undoStatus`) can.",
]


LATE_ANSWERS = [
    "## Late answers", "",
    "A client that keeps answers while the network is away hands them in later. Anki counts from the moment "
    "an answer reaches it, both back to the last review and on to the next, so answers of one sitting handed "
    "in three days on would look like a card remembered for three days. These methods store what Anki would "
    "have made of the answer when it was given, and store it once.", "",
    "* `scheduling.snapshot` gives, per card, `lastReview` (the review ID of its last rating, `\"0\"` without "
    "one), `scheduling`, and `before`: an opaque record of the note's cards that `scheduling.retract` needs.",
    "* `scheduling.record` takes the rating, `answeredAt` (Unix milliseconds: it becomes the review ID) and "
    "`after`, the `lastReview` the reader answered on. `outcome` says what became of it: `recorded`; `already` "
    "(that review of that card is there: a repeated call changes nothing); `superseded` (the card was rated "
    "elsewhere since `after`; nothing is stored); `suspended` (nothing is stored). A card Anki buried today "
    "is answered all the same. With `before`, the call fails with `conflict` and `data.details.reason` "
    "`staleSnapshot` if the note's cards changed since. The reason `timeTaken` means another card has that "
    "review ID: try the next millisecond.",
    "* `scheduling.retract` takes back a recorded answer, whatever was written since: the review goes, the "
    "note's cards and today's counts are as before. `outcome` is `retracted`, `absent` (no such review: a "
    "repeated call), `answeredSince` (the card has a later rating) or `synced` (the review has left with a "
    "sync, and a sync cannot remove it elsewhere); the last three change nothing.", "",
    "The interval, stability, difficulty, due day and review log are those of the same answer given on time, "
    "the load balancer and easy days included. Two things differ. The load balancer weighs the other cards' "
    "due days as they are when the answer comes in, so answers handed in in another order than they were given "
    "may land some days apart. And a learning step that has passed the 04:00 rollover by the time the answer "
    "comes in is not lengthened by the little (at most five minutes) Anki adds to steps. An answer of an "
    "earlier day neither buries its siblings today nor counts against today's limits.", "",
    "Recording and retracting are one SQLite transaction each: killed at any point, the collection holds all "
    "of it or nothing. Both empty the undo stack. The tests compare them with Anki's own answers under a "
    "clock set to each moment (`tests/test_answers.py`); run them again when the `anki` version changes.",
]


def main() -> None:
    core = sorted(name for name, method in METHODS.items() if not method.extension)
    extra = sorted(name for name, method in METHODS.items() if method.extension)
    out = ["# Method reference", "",
           "Generated from the registry by `tools/gen_methods_doc.py`. `name?` is optional; `name=value` shows "
           "the default. Every collection method also accepts an optional `session`.", "",
           f"## API v1 (Anki-Connect compatible) — {len(core)} methods", "",
           "Same names, parameters, results and error codes as Anki-Connect's "
           "[API v1](https://git.sr.ht/~foosoft/anki-connect/tree/master/item/API_V1.md). "
           "*Operation* methods return a handle; anki-cli completes them before replying, so "
           "`operations.get` returns the final result at once.", "", *table(core), "",
           f"## anki-cli extensions — {len(extra)} methods", "",
           "Same conventions as v1 (references, string IDs, `{\"items\": [...]}` for bulk results).", "",
           *table(extra), "",
           *UNDO_MARKERS, "",
           *LATE_ANSWERS, "",
           f"## Legacy actions — {len(legacy.ACTIONS)}", "",
           "All Anki-Connect legacy actions at `POST /` with `action`/`version`/`params`:", ""]
    out.append(", ".join(f"`{name}`" for name in sorted(legacy.ACTIONS)))
    target = Path(__file__).resolve().parents[1] / "docs" / "methods.md"
    target.write_text("\n".join(out) + "\n", encoding="utf-8")
    print(f"wrote {target} ({len(core)} v1, {len(extra)} extensions, {len(legacy.ACTIONS)} legacy)")


if __name__ == "__main__":
    main()
