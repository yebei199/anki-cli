"""scheduling.record, .snapshot, .retract and decks.handOut (docs/methods.md, "Late answers").

The oracle is Anki itself on time: the same answers through scheduling.predict and scheduling.answer
with the clock standing where each was given. A copy of the collection gets them late, in pieces and
more than once, and must end up the same row for row."""

from __future__ import annotations

import json
import os
import random
import shutil
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from clocked import ZONE, Clocked, RefusedError, World

START = datetime(2027, 1, 11, 10, 0, tzinfo=ZONE)  # a Monday
RATINGS = ("again", "again", "hard", "good", "good", "good", "easy")
#: Random cases; ANKICLI_CASES asks for more.
CASES = int(os.environ.get("ANKICLI_CASES", "6"))


@pytest.fixture(scope="module")
def clock(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Clocked]:
    helper = Clocked(tmp_path_factory.mktemp("clock"))
    yield helper
    helper.close()


@dataclass
class Given:
    """One answer: when it was given, and the review Anki made of it on time (None: not possible)."""

    at: datetime
    card: str
    rating: str
    elapsed: int
    review: int | None = None
    after: str = "0"


@dataclass
class Case:
    seed: int
    balance: bool = True
    cards: list[str] = field(default_factory=list)
    given: list[Given] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.random = random.Random(self.seed)


def build(world: World, case: Case) -> None:
    """Notes with one and two cards in two subdecks, with some history, among a load of other reviews."""
    pick = case.random
    world.clock.set(START - timedelta(days=40))
    world.rpc("config.set", key="fsrs", value=True)
    world.rpc("config.set", key="loadBalancerEnabled", value=case.balance)
    world.rpc("config.set", key="applyAllParentLimits", value=pick.random() < 0.3)
    world.rpc(
        "deckPresets.update",
        preset={"id": "1"},
        settings={
            "learnStepsMinutes": pick.choice([[1, 10], [1], [10, 60], [1, 900]]),
            "relearnStepsMinutes": pick.choice([[10], [], [5, 600]]),
            "buryNew": pick.random() < 0.7,
            "buryReviews": pick.random() < 0.7,
            "buryDayLearning": pick.random() < 0.5,
            "newPerDay": pick.choice([3, 20]),
            "reviewsPerDay": pick.choice([5, 200]),
            "leechThreshold": pick.choice([2, 8]),
            "easyDaysPercentages": pick.choice([[1] * 7, [1, 1, 0.5, 1, 1, 0, 0.5]]),
        },
    )
    decks = ["Main::EN", "Main::JA"]
    for deck in decks:
        world.rpc("decks.create", name=deck)
    world.rpc("decks.setCurrent", deck={"name": "Main"})
    for i in range(6):
        made = world.rpc(
            "notes.create",
            noteType={"name": pick.choice(["Basic", "Basic (and reversed card)"])},
            deck={"name": pick.choice(decks)},
            fields={"Front": f"{case.seed} {i}", "Back": "b"},
        )
        case.cards += made["cardIds"]
    for card in pick.sample(case.cards, len(case.cards) // 2):
        at = START - timedelta(days=pick.randint(8, 39), minutes=pick.randint(0, 600))
        for _ in range(pick.randint(1, 4)):
            if at < START - timedelta(days=1):
                on_time(
                    world,
                    Given(
                        at, card, pick.choice(("good", "good", "easy", "again")), 4000
                    ),
                )
            at += timedelta(minutes=pick.choice([5, 700, 3000, 9000]))
    load = [
        world.rpc(
            "notes.create",
            noteType={"name": "Basic"},
            deck={"name": pick.choice(decks)},
            fields={"Front": f"load {i}", "Back": "b"},
        )["cardIds"][0]
        for i in range(40)
    ]
    today = world.sql(
        "select cast((? - crt) / 86400 as integer) from col", START.timestamp()
    )[0][0]
    for card in load:
        world.sql(
            "update cards set type = 2, queue = 2, ivl = 9, reps = 3, due = ? where id = ?",
            today + pick.randint(0, 40),
            int(card),
        )


def on_time(world: World, answer: Given) -> None:
    """The stock way: Anki's queue standing (and with it the load balancer), a prediction, an answer."""
    world.clock.set(answer.at)
    state = world.rpc("cards.get", id=answer.card)["scheduling"]
    if state["queue"] == "suspended":
        return
    if state["queue"].startswith("buried"):
        world.rpc("cards.unbury", ids=[answer.card])
    world.rpc("scheduling.getQueue")
    predicted = world.rpc("scheduling.predict", cardId=answer.card)
    made = world.rpc(
        "scheduling.answer",
        cardId=answer.card,
        rating=answer.rating,
        stateToken=predicted["stateToken"],
        elapsedMs=answer.elapsed,
    )
    answer.review = int(made["reviewId"])


def give(case: Case, count: int) -> None:
    """Answers over some days, thick around the 04:00 rollover, a few cards coming up again and again."""
    pick = case.random
    at = START + timedelta(minutes=pick.randint(0, 900))
    favourites = pick.sample(case.cards, 4)
    for _ in range(count):
        case.given.append(
            Given(
                at,
                pick.choice(favourites + case.cards),
                pick.choice(RATINGS),
                pick.randint(500, 70_000),
            )
        )
        if pick.random() < 0.25:
            at = at.replace(hour=3, minute=pick.randint(50, 59)) + timedelta(days=1)
        else:
            at += timedelta(minutes=pick.choice([1, 2, 11, 30, 400, 1500]))


def follow(given: list[Given], history: World) -> None:
    """What each answer came after: the card's last review before it."""
    last = {
        str(row[0]): row[1]
        for row in history.sql(
            "select cid, max(id) from revlog where ease > 0 group by cid"
        )
    }
    for answer in given:
        answer.after = str(last.get(answer.card, 0))
        if answer.review:
            last[answer.card] = answer.review


def record(world: World, answer: Given, at: int | None = None) -> dict:
    snapshot = world.rpc("scheduling.snapshot", cardIds=[answer.card])["items"][0][
        "result"
    ]
    review = at or answer.review or int(answer.at.timestamp() * 1000)
    out = world.rpc(
        "scheduling.record",
        cardId=answer.card,
        rating=answer.rating,
        answeredAt=review,
        after=answer.after,
        elapsedMs=answer.elapsed,
        before=snapshot["before"],
    )
    return {**out, "before": snapshot["before"]}


def settled(dump: dict) -> dict:
    """A dump with intraday learning times apart: Anki counts them in whole seconds of its own clock."""
    cards, times = {}, {}
    for cid, row in dump["cards"].items():
        due = row[5]
        if due > 1_000_000_000:
            times[cid] = due
            due = "time"
        cards[cid] = [*row[:5], due, *row[6:-1], json.loads(row[-1] or "{}")]
    return {**dump, "cards": cards, "times": times}


def same(late: dict, reference: dict) -> None:
    got, want = settled(late), settled(reference)
    # A step that passed the rollover when handed in has lost the little Anki lengthens steps by (at
    # most five minutes); elsewhere only the second may differ.
    slack = {
        cid: abs(got["times"][cid] - want["times"][cid])
        for cid in want["times"]
        if cid in got["times"]
    }
    assert all(gap <= 300 for gap in slack.values()), slack
    for name in ("reviews", "cards", "tags", "decks"):
        assert got[name] == want[name], name


def twins(world: World, case: Case) -> tuple[World, World]:
    world.shut()
    copies = [
        world.clock.world(world.base.with_name(f"{world.base.name}-{kind}"))
        for kind in ("ref", "late")
    ]
    for copy in copies:
        shutil.copytree(world.base, copy.base)
    return copies[0], copies[1]


def reach(world: World, at: datetime) -> dict:
    world.clock.set(at)
    world.rpc("scheduling.getQueue")  # turns the day, if it has turned
    return world.dump()


@pytest.mark.parametrize("seed", range(CASES))
def test_late_answers_end_up_as_if_on_time(
    clock: Clocked, tmp_path: Path, seed: int
) -> None:
    case = Case(seed)
    world = clock.world(tmp_path / "base")
    build(world, case)
    give(case, 24)
    reference, late = twins(world, case)
    follow_from = clock.world(world.base)
    for answer in case.given:
        on_time(reference, answer)
    follow(case.given, follow_from)

    # Handed in in the order given, whenever the network lets it: at once or up to nine days on.
    pick = case.random
    now = case.given[0].at
    for i, answer in enumerate(case.given):
        waits = pick.choice([0, 0, 0, 20, 400, 1440, 4400, 13_000]) if i % 5 == 0 else 0
        now = max(now, answer.at + timedelta(seconds=1)) + timedelta(minutes=waits)
        clock.set(now)
        out = record(late, answer)
        assert out["outcome"] == ("recorded" if answer.review else "suspended")
        if answer.review and pick.random() < 0.3:
            before = late.dump()
            assert record(late, answer)["outcome"] == "already"
            assert late.dump() == before
    for again in pick.sample([a for a in case.given if a.review], 4):
        assert record(late, again)["outcome"] == "already"

    same(
        reach(late, now + timedelta(seconds=5)),
        reach(reference, now + timedelta(seconds=5)),
    )
    same(
        reach(late, now + timedelta(days=2)), reach(reference, now + timedelta(days=2))
    )


@pytest.mark.parametrize("seed", range(100_000, 100_000 + CASES))
def test_the_first_to_arrive_counts(clock: Clocked, tmp_path: Path, seed: int) -> None:
    """Two devices answer from the same start and hand in by turns. Without the load balancer: it
    weighs the other cards' days, which stand differently when the cards come in another order."""
    case, world = Case(seed, balance=False), clock.world(tmp_path / "base")
    build(world, case)
    give(case, 20)
    pick = case.random
    reference, late = twins(world, case)
    last = {
        str(row[0]): row[1]
        for row in clock.world(world.base).sql(
            "select cid, max(id) from revlog where ease > 0 group by cid"
        )
    }
    # Each device follows its own answers; it knows nothing of the other's.
    devices: list[list[Given]] = [[], []]
    seen = [dict(last), dict(last)]
    for i, answer in enumerate(case.given):
        device = pick.randrange(2)
        answer.review = int(answer.at.timestamp() * 1000) + i
        answer.after = str(seen[device].get(answer.card, 0))
        seen[device][answer.card] = answer.review
        devices[device].append(answer)

    end = case.given[-1].at + timedelta(days=pick.choice([0, 1, 5]), seconds=30)
    clock.set(end)
    counted: list[Given] = []
    while any(devices):
        queue = pick.choice([device for device in devices if device])
        for _ in range(min(len(queue), pick.randint(1, 6))):
            answer = queue.pop(0)
            wins = answer.after == str(last.get(answer.card, 0))
            out = record(late, answer)
            assert out["outcome"] in (
                ("recorded", "suspended") if wins else ("superseded",)
            )
            if out["outcome"] == "recorded":
                last[answer.card] = answer.review or 0
                counted.append(answer)

    for answer in sorted(counted, key=lambda a: a.at):
        clock.set(answer.at)
        if reference.rpc("cards.get", id=answer.card)["scheduling"]["queue"].startswith(
            "buried"
        ):
            reference.rpc("cards.unbury", ids=[answer.card])
        assert record(reference, answer)["outcome"] == "recorded"
    assert {row[0] for row in late.dump()["reviews"]} >= {
        answer.review for answer in counted
    }
    same(
        reach(late, end + timedelta(days=2)), reach(reference, end + timedelta(days=2))
    )


@pytest.mark.parametrize("seed", range(200_000, 200_000 + CASES))
def test_retract_leaves_no_trace(clock: Clocked, tmp_path: Path, seed: int) -> None:
    case = Case(seed)
    world = clock.world(tmp_path / "base")
    build(world, case)
    give(case, 8)
    pick = case.random
    follow(case.given, world)
    waits = timedelta(days=pick.choice([0, 0, 1, 4]))
    for answer in case.given:
        answer.after = world.rpc("scheduling.snapshot", cardIds=[answer.card])["items"][
            0
        ]["result"]["lastReview"]
        clock.set(answer.at + waits + timedelta(seconds=2))
        world.rpc("scheduling.getQueue")
        before = world.dump()
        out = record(world, answer)
        if out["outcome"] == "suspended":
            continue
        assert world.dump() != before
        world.rpc(
            "config.set", key="between", value=answer.review
        )  # another client's step on top
        taken = {
            "cardId": answer.card,
            "reviewId": out["lastReview"],
            "before": out["before"],
        }
        assert world.rpc("scheduling.retract", **taken)["outcome"] == "retracted"
        assert world.dump() == before
        after = world.dump()
        assert world.rpc("scheduling.retract", **taken)["outcome"] == "absent"
        assert world.dump() == after
        assert (
            record(world, answer)["outcome"] == "recorded"
        )  # and it goes on from there


def test_retract_refuses_what_it_cannot_take_back(
    clock: Clocked, tmp_path: Path
) -> None:
    world, case = clock.world(tmp_path / "base"), Case(1)
    build(world, case)
    clock.set(START)
    first = Given(START - timedelta(minutes=30), case.cards[0], "good", 1000)
    first.after = world.rpc("scheduling.snapshot", cardIds=[first.card])["items"][0][
        "result"
    ]["lastReview"]
    one = record(world, first)
    second = Given(
        START - timedelta(minutes=10),
        case.cards[0],
        "good",
        1000,
        after=one["lastReview"],
    )
    two = record(world, second)
    held = world.dump()
    taken = {
        "cardId": first.card,
        "reviewId": one["lastReview"],
        "before": one["before"],
    }
    assert world.rpc("scheduling.retract", **taken)["outcome"] == "answeredSince"
    world.sql("update revlog set usn = 7 where id = ?", int(two["lastReview"]))
    taken = {
        "cardId": first.card,
        "reviewId": two["lastReview"],
        "before": two["before"],
    }
    assert world.rpc("scheduling.retract", **taken)["outcome"] == "synced"
    with pytest.raises(RefusedError) as refused:
        world.rpc("scheduling.retract", **{**taken, "cardId": case.cards[1]})
    assert refused.value.kind == "invalidParams"
    assert world.dump() == held


def test_record_refuses(clock: Clocked, tmp_path: Path) -> None:
    world, case = clock.world(tmp_path / "base"), Case(2)
    build(world, case)
    clock.set(START)
    fresh = [
        card
        for card in case.cards
        if world.rpc("cards.get", id=card)["scheduling"]["repetitions"] == 0
    ]
    at = int((START - timedelta(hours=1)).timestamp() * 1000)
    ask = {"cardId": fresh[0], "rating": "good", "answeredAt": at, "after": "0"}
    held = world.dump()

    def refusal(**changed: object) -> RefusedError:
        with pytest.raises(RefusedError) as refused:
            world.rpc("scheduling.record", **{**ask, **changed})
        return refused.value

    assert (
        refusal(answeredAt=at + 2 * 3_600_000).kind == "invalidParams"
    )  # tomorrow's clock
    assert refusal(cardId="5").kind == "notFound"
    stale = refusal(before={"cards": {}, "leech": False})
    assert (stale.kind, stale.details["reason"]) == ("conflict", "staleSnapshot")
    assert world.dump() == held
    assert world.rpc("scheduling.record", **ask)["outcome"] == "recorded"
    taken = refusal(cardId=fresh[-1])
    assert (taken.kind, taken.details["reason"]) == ("conflict", "timeTaken")


@pytest.mark.parametrize("taking_back", [False, True])
def test_a_kill_anywhere_leaves_it_whole(tmp_path: Path, taking_back: bool) -> None:
    """Killed before each of the calls into Anki an answer or its retraction makes, then sent again."""
    clock, case = Clocked(tmp_path), Case(3)
    base = clock.world(tmp_path / "base")
    build(base, case)
    seen = {
        card: base.rpc("scheduling.snapshot", cardIds=[card])["items"][0]["result"]
        for card in case.cards
    }
    card = next(
        c
        for c in case.cards
        if len(seen[c]["before"]["cards"]) == 2 and seen[c]["lastReview"] != "0"
    )
    answer = Given(START, card, "again", 3000, after=seen[card]["lastReview"])
    later = START + timedelta(days=3)
    clock.set(later)
    base.rpc("scheduling.getQueue")
    if taking_back:
        out = record(base, answer)
        method, params = (
            "scheduling.retract",
            {"cardId": card, "reviewId": out["lastReview"], "before": out["before"]},
        )
    else:
        snapshot = base.rpc("scheduling.snapshot", cardIds=[card])["items"][0]["result"]
        method, params = (
            "scheduling.record",
            {
                "cardId": card,
                "rating": answer.rating,
                "answeredAt": int(START.timestamp() * 1000),
                "after": answer.after,
                "elapsedMs": answer.elapsed,
                "before": snapshot["before"],
            },
        )
    base.shut()
    whole = clock.world(tmp_path / "whole")
    shutil.copytree(base.base, whole.base)
    whole.die_at(0)
    assert whole.rpc(method, **params)["outcome"] in {"recorded", "retracted"}
    calls, expected = whole.calls(), whole.dump()
    clock.close()
    assert calls > 4  # it takes several steps

    def killed_at(call: int) -> tuple[str, dict]:
        directory = tmp_path / f"killed-{call}"
        directory.mkdir()
        shutil.copytree(base.base, directory / "base")
        mine = Clocked(directory)
        mine.set(later)
        world = mine.world(directory / "base")
        world.die_at(call)
        with pytest.raises(ConnectionError):
            world.rpc(method, **params)
        mine.start()
        try:
            return world.rpc(method, **params)["outcome"], world.dump()
        finally:
            mine.close()

    with ThreadPoolExecutor(4) as pool:
        ends = list(pool.map(killed_at, range(1, calls + 1)))
    for outcome, dump in ends:
        same(dump, expected)
        assert outcome in {"recorded", "already", "retracted", "absent"}
    # Killed early it is done over, killed after the commit it is found done.
    assert len({outcome for outcome, _ in ends}) == 2


def test_hand_out_is_reviewable_of_each_deck(clock: Clocked, tmp_path: Path) -> None:
    world, case = clock.world(tmp_path / "base"), Case(4)
    build(world, case)
    names = ["Main::EN", "Main", "Main::JA"]
    clock.set(START + timedelta(days=5))
    world.rpc("scheduling.getQueue")
    world.rpc("cards.setFlags", ids=[case.cards[0]], flag=2)
    marks = [
        world.rpc("collection.undoStatus"),
        world.rpc("config.get", key="curDeck"),
        world.rpc("collection.info")["modifiedAt"],
        world.dump(),
    ]
    got = world.rpc("decks.handOut", decks=[{"name": name} for name in names])
    assert [
        world.rpc("collection.undoStatus")["undo"],
        world.rpc("config.get", key="curDeck"),
        world.rpc("collection.info")["modifiedAt"],
        world.dump(),
    ] == [marks[0]["undo"], *marks[1:]]
    assert any(entry["cards"] for entry in got)
    for name, entry in zip(names, got, strict=True):
        world.rpc("decks.setCurrent", deck={"name": name})
        assert entry == world.rpc(
            "decks.reviewable", deck={"name": name}, fetchLimit=1000
        )
    with pytest.raises(RefusedError):
        world.rpc("decks.handOut", decks=[{"name": "Main"}, {"name": "nowhere"}])
