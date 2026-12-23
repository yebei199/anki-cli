"""Collections behind a clock the test sets: a helper process under libfaketime, and its client.

Anki's scheduler reads the system clock, so what it does days later can only be seen by moving that
clock. The process runs the app itself (no HTTP) and answers one JSON line per request."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

#: Where distributions put libfaketime; FAKETIME_LIB names another place.
LIBRARIES = (
    "/usr/lib/x86_64-linux-gnu/faketime/libfaketimeMT.so.1",
    "/usr/lib/aarch64-linux-gnu/faketime/libfaketimeMT.so.1",
    "/usr/lib64/faketime/libfaketimeMT.so.1",
    "/usr/lib/faketime/libfaketimeMT.so.1",
)
#: The collections' time zone. Their day turns at 04:00.
ZONE = timezone(timedelta(hours=8))
#: What a card's row, a review and a deck's counts hold, but for mod and usn: when they were written.
CARDS = "id, nid, did, ord, type, queue, due, ivl, factor, reps, lapses, left, odue, odid, flags, data"
REVIEWS = "id, cid, ease, ivl, lastIvl, factor, time, type"


class RefusedError(Exception):
    def __init__(self, error: dict) -> None:
        super().__init__(error["message"])
        self.kind = error["data"]["type"]
        self.details = error["data"].get("details") or {}


def faketime() -> str:
    for path in (os.environ.get("FAKETIME_LIB", ""), *LIBRARIES):
        if path and Path(path).exists():
            return path
    raise pytest.skip.Exception(
        "libfaketime is not installed (name it in FAKETIME_LIB)"
    )


class Clocked:
    """The helper process; ``at`` is its clock, which runs on from where it is set."""

    def __init__(self, directory: Path) -> None:
        self.file = directory / "clock"
        self.move(0.0)
        self.start()

    def start(self) -> None:
        self.process = subprocess.Popen(
            [sys.executable, __file__],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
            env={
                **os.environ,
                "LD_PRELOAD": faketime(),
                "FAKETIME_TIMESTAMP_FILE": str(self.file),
                "FAKETIME_NO_CACHE": "1",
                "FAKETIME_DONT_FAKE_MONOTONIC": "1",
                "TZ": "CST-8",
                # What this process imports from, wherever that is set.
                "PYTHONPATH": os.pathsep.join(
                    [
                        str(Path(__file__).parents[1] / "src"),
                        *filter(None, sys.path),  # noqa: TID251 - read, not changed
                    ]
                ),
            },
        )

    def move(self, offset: float) -> None:
        # libfaketime reads the file at every call: replace it whole.
        fresh = self.file.with_suffix(".next")
        fresh.write_text(f"{offset:+.6f}\n")
        fresh.replace(self.file)

    def set(self, at: datetime) -> None:
        self.move(at.timestamp() - time.time())

    def ask(self, **request: Any) -> Any:  # noqa: ANN401 - whatever the method returns
        assert self.process.stdin and self.process.stdout
        self.process.stdin.write(json.dumps(request) + "\n")
        self.process.stdin.flush()
        line = self.process.stdout.readline()
        if not line:
            raise ConnectionError(f"the helper is gone: {self.process.wait()}")
        answer = json.loads(line)
        if "error" in answer:
            raise RefusedError(answer["error"])
        return answer["result"]

    def world(self, base: Path) -> World:
        return World(self, base)

    def close(self) -> None:
        if self.process.stdin:
            self.process.stdin.close()
        self.process.wait(30)


class World:
    """One collection of the helper."""

    def __init__(self, clock: Clocked, base: Path) -> None:
        self.clock, self.base = clock, base

    def rpc(self, method: str, **params: Any) -> Any:  # noqa: ANN401
        return self.clock.ask(base=str(self.base), method=method, params=params)

    def sql(self, statement: str, *values: Any) -> list:  # noqa: ANN401
        return self.clock.ask(base=str(self.base), sql=statement, values=values)

    def die_at(self, command: int) -> None:
        """Kill the helper right before its ``command``-th call into Anki from now on (0: only count)."""
        self.clock.ask(base=str(self.base), die_at=command)

    def calls(self) -> int:
        """The calls into Anki since die_at."""
        return self.clock.ask(base=str(self.base), calls=True)

    def shut(self) -> None:
        self.clock.ask(base=str(self.base), shut=True)

    def dump(self) -> dict:
        """Everything an answer may change."""
        decks = self.counts(
            self.rpc("decks.tree")["children"]
        )  # first: it ends yesterday's burying
        return {
            "cards": {
                row[0]: row[1:]
                for row in self.sql(f"select {CARDS} from cards order by id")
            },
            "reviews": self.sql(f"select {REVIEWS} from revlog order by id"),
            "tags": self.sql("select id, tags from notes order by id"),
            "decks": decks,
        }

    def counts(self, nodes: list[dict]) -> list:
        return [
            (
                node["name"],
                node["new"],
                node["learning"],
                node["review"],
                self.counts(node["children"]),
            )
            for node in nodes
        ]


# -- the helper process ------------------------------------------------------------------------------


def arm(col: Any, command: int) -> list[int]:  # noqa: ANN401 - anki's Collection
    """Count the calls into Anki from here on, and die right before the ``command``-th (0: never)."""
    run, calls = col._backend._run_command, [0]

    def counting(*args: Any) -> bytes:  # noqa: ANN401
        calls[0] += 1
        if calls[0] == command:
            os.kill(os.getpid(), signal.SIGKILL)
        return run(*args)

    col._backend._run_command = counting
    return calls


def serve() -> None:
    from ankicli.app import App  # noqa: PLC0415 - only in the helper
    from ankicli.errors import from_exception  # noqa: PLC0415
    from ankicli.host import HostOptions  # noqa: PLC0415
    from ankicli.profiles import Profiles  # noqa: PLC0415

    apps: dict[str, App] = {}
    armed: dict[str, list[int]] = {}

    def answer(request: dict) -> Any:  # noqa: ANN401
        base = request["base"]
        if request.get("shut"):
            if base in apps:
                apps.pop(base).close()
            return None
        app = apps.get(base) or apps.setdefault(
            base, App(Profiles(base, options=HostOptions(backup_minutes=0)))
        )
        host = app.profiles.host(None)
        if "sql" in request:
            return host.run(lambda col: col.db.all(request["sql"], *request["values"]))
        if "die_at" in request:
            armed[base] = host.run(lambda col: arm(col, request["die_at"]))
            return None
        if "calls" in request:
            return armed[base][0]
        return app.call(request["method"], request["params"])

    for line in sys.stdin:
        try:
            reply = {"result": answer(json.loads(line))}
        except Exception as error:  # noqa: BLE001 - told to the test
            reply = {"error": from_exception(error).record()}
        print(json.dumps(reply), flush=True)
    for app in apps.values():
        app.close()


if __name__ == "__main__":
    serve()
