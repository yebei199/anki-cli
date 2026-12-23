"""Answers given earlier: recorded once, scheduled as of the day they were given, taken back.

Anki's own answer works out the days since the last review from today, and counts the next due day
from today. An answer that reaches the collection late would so be scheduled as if the card had been
remembered all the while, and a card learnt in one sitting would look known for days. Here the
collection is first put back, inside a transaction that is always rolled back, to how the days lay
when the answer was given; Anki's scheduler is asked there, and what it said is then stored. See
docs/methods.md, "Late answers"."""

from __future__ import annotations

import time
from collections.abc import Generator
from contextlib import contextmanager
from typing import TYPE_CHECKING

from ..errors import ApiError
from .cards import Cards

if TYPE_CHECKING:  # pragma: no cover
    from anki.cards import Card
    from anki.dbproxy import DBProxy
    from anki.scheduler_pb2 import SchedulingState

DAY = 86400
#: How far ahead of this clock an answer may lie: clocks of one network differ by less.
CLOCK_SLACK = 60
#: Card.due is a day number below this and a Unix time from it on (Anki's own rule).
TIMESTAMP_FROM = 1_000_000_000

NEW, REVIEW = 0, 2  # cards.type
QUEUE_NEW, QUEUE_LEARNING, QUEUE_REVIEW, QUEUE_DAY_LEARNING = 0, 1, 2, 3
QUEUE_SUSPENDED, QUEUE_BURIED_BY_SCHEDULER, QUEUE_BURIED_BY_USER = -1, -2, -3
BURIED = (QUEUE_BURIED_BY_SCHEDULER, QUEUE_BURIED_BY_USER)

#: What an answer changes in a card's row, besides mod and usn.
SCHEDULE = ("type", "queue", "due", "ivl", "factor", "reps", "lapses", "left", "data")
LEECH = "leech"


def days_or_seconds(seconds: int, until_rollover: int) -> int:
    """A learning step as the review log keeps it: negative seconds, or days once it passes the rollover."""
    if seconds < until_rollover:
        return -seconds
    return (seconds - until_rollover) // DAY + 1


def step_of(state: SchedulingState) -> int | None:
    """The learning step a normal state waits, in seconds; None for new and review states."""
    kind = state.normal.WhichOneof("kind")
    if kind == "learning":
        return state.normal.learning.scheduled_secs
    if kind == "relearning":
        return state.normal.relearning.learning.scheduled_secs
    return None


class Answers(Cards):
    # -- transactions ----------------------------------------------------------------------

    @property
    def db(self) -> DBProxy:
        assert self.col.db is not None  # only a closed collection has none
        return self.col.db

    def forget_queue(self) -> None:
        """Have Anki build its study queue (and its load balancer) anew when next asked."""
        self.db.execute("update col set mod = mod")

    @contextmanager
    def one_transaction(self, keep: bool) -> Generator[None]:
        """Run the body as one SQLite transaction, committed at its end only if ``keep``."""
        backend = self.col._backend
        backend.db_begin()
        kept = False
        try:
            yield
            if keep:
                backend.db_commit()
                kept = True
        finally:
            if not kept:
                backend.db_rollback()
                self.forget_queue()

    # -- reading ---------------------------------------------------------------------------

    def last_review(self, cid: int) -> int:
        """The review ID of the card's last rating, 0 without one. Manual rescheduling is none."""
        return (
            self.db.scalar("select max(id) from revlog where cid = ? and ease > 0", cid)
            or 0
        )

    def rows_of(self, nid: int) -> dict[int, dict]:
        rows = self.db.all(
            f"select id, {', '.join(SCHEDULE)} from cards where nid = ? order by id",
            nid,
        )
        return {row[0]: dict(zip(SCHEDULE, row[1:], strict=True)) for row in rows}

    def before(self, card: Card) -> dict:
        """What scheduling.retract needs to put the note's cards back."""
        return {
            "cards": {str(cid): row for cid, row in self.rows_of(card.nid).items()},
            "leech": self.note(card.nid).has_tag(LEECH),
        }

    def scheduling_snapshot(self, cardIds: list[str]) -> dict:  # noqa: N803 - the method's parameters
        def snapshot(value: str) -> dict:
            card = self.card(value)
            return {
                "cardId": str(card.id),
                "lastReview": str(self.last_review(card.id)),
                "scheduling": self.state_record(card),
                "before": self.before(card),
            }

        return self.many(cardIds, snapshot, True)

    # -- recording -------------------------------------------------------------------------

    def scheduling_record(
        self,
        *,
        cardId: str,  # noqa: N803 - the method's parameters
        rating: str,
        answeredAt: int,  # noqa: N803
        after: str,
        elapsedMs: int = 0,  # noqa: N803
        before: dict | None = None,
    ) -> dict:
        card = self.card(cardId)
        owner = self.db.scalar("select cid from revlog where id = ?", answeredAt)
        if owner == card.id:
            return self.recorded("already", card)
        if owner is not None:
            raise ApiError(
                "conflict",
                "Another card was answered at that millisecond.",
                {"reason": "timeTaken"},
            )
        last = self.last_review(card.id)
        if str(last) != after:
            return self.recorded("superseded", card)
        if card.queue == QUEUE_SUSPENDED:
            return self.recorded("suspended", card)
        if card.odid:
            raise ApiError("invalidState", "The card is in a filtered deck.")
        if answeredAt <= last or answeredAt / 1000 > time.time() + CLOCK_SLACK:
            raise ApiError(
                "invalidParams",
                "answeredAt must lie after the last review and not ahead of now.",
            )
        if before is not None and before != self.before(card):
            raise ApiError(
                "conflict",
                "The note's cards changed since the snapshot.",
                {"reason": "staleSnapshot"},
            )
        given = answeredAt // 1000
        late = max(0, (self.col.sched.day_cutoff - 1 - given) // DAY)
        chosen = self.state_as_given(card, rating, late)
        with self.one_transaction(keep=True):
            self.store_answer(
                card,
                rating,
                chosen,
                answered_at=answeredAt,
                elapsed_ms=elapsedMs,
                late=late,
            )
        return self.recorded("recorded", card)

    def recorded(self, outcome: str, card: Card) -> dict:
        return {
            "cardId": str(card.id),
            "outcome": outcome,
            "lastReview": str(self.last_review(card.id)),
            "scheduling": self.state_record(self.card(card.id)),
        }

    def state_as_given(self, card: Card, rating: str, late: int) -> SchedulingState:
        """What Anki's scheduler makes of the rating ``late`` days ago, load balancer included.

        Moving every due day and the last review forward by as many days gives the scheduler the
        same distances it would have seen on that day."""
        with self.one_transaction(keep=False):
            self.forget_queue()
            if late:
                self.db.execute(
                    "update cards set due = due + ? where type != 0 and due < ?",
                    late,
                    TIMESTAMP_FROM,
                )
                moved = self.card(card.id)
                reviewed = moved.last_review_time or self.last_review(card.id) // 1000
                if moved.type != NEW and reviewed:
                    moved.last_review_time = reviewed + late * DAY
                    self.col.update_card(moved)
                self.turn_easy_days(card.did, late)
            self.col._backend.get_queued_cards(
                fetch_limit=0, intraday_learning_only=False
            )
            states = self.col._backend.get_scheduling_states(card.id)
            return getattr(states, rating)

    def turn_easy_days(self, did: int, late: int) -> None:
        """Easy days go by the weekday from today: turn them back by the days gone."""
        from anki.decks import DeckId  # noqa: PLC0415 - anki is imported late everywhere

        preset = self.col.decks.config_dict_for_deck_id(DeckId(did))
        easy = preset.get("easyDaysPercentages")
        if easy and late % 7:
            preset["easyDaysPercentages"] = [easy[(day - late) % 7] for day in range(7)]
            self.col.decks.update_config(preset)

    def store_answer(
        self,
        card: Card,
        rating: str,
        chosen: SchedulingState,
        *,
        answered_at: int,
        elapsed_ms: int,
        late: int,
    ) -> None:
        """Answer now with the state worked out, then correct what Anki counted from now."""
        from anki.scheduler.v3 import CardAnswer  # noqa: PLC0415 - anki is imported late everywhere

        if card.queue in BURIED:
            self.col.sched.unbury_cards([card.id])
        self.forget_queue()
        cid = card.id
        card = self.card(cid)
        queue = card.queue
        siblings = self.rows_of(card.nid)
        current = self.col._backend.get_scheduling_states(cid).current
        now = int(time.time())
        self.col._backend.answer_card_raw(
            CardAnswer(
                card_id=cid,
                current_state=current,
                new_state=chosen,
                rating={
                    "again": CardAnswer.AGAIN,
                    "hard": CardAnswer.HARD,
                    "good": CardAnswer.GOOD,
                    "easy": CardAnswer.EASY,
                }[rating],
                answered_at_millis=answered_at,
                milliseconds_taken=max(0, min(elapsed_ms, card.time_limit())),
            ).SerializeToString()
        )
        self.count_from_given(
            cid, current, chosen, answered_at=answered_at, now=now, late=late
        )
        if late:
            self.leave_today_alone(card, queue, siblings)

    def count_from_given(
        self,
        cid: int,
        current: SchedulingState,
        chosen: SchedulingState,
        *,
        answered_at: int,
        now: int,
        late: int,
    ) -> None:
        """The due day or time, and the logged steps, from when the answer was given."""
        given = answered_at // 1000
        until_rollover = self.col.sched.day_cutoff - late * DAY - given
        card = self.card(cid)
        step = step_of(chosen)
        if step is None:
            card.due -= late
        else:
            logged = days_or_seconds(step, until_rollover)
            self.db.execute(
                "update revlog set ivl = ? where id = ?", logged, answered_at
            )
            queue = QUEUE_LEARNING if logged <= 0 else QUEUE_DAY_LEARNING
            if logged > 0:
                card.due = self.col.sched.today - late + logged
            else:
                # Anki lengthens a step by a little of its own; a step it already took for days has none.
                waits = card.due - now if card.due >= TIMESTAMP_FROM else step
                card.due = given + waits
            if card.queue != QUEUE_SUSPENDED:  # a leech is suspended by its answer
                card.queue = queue
        previous = step_of(current)
        if previous is not None:
            self.db.execute(
                "update revlog set lastIvl = ? where id = ?",
                days_or_seconds(previous, until_rollover),
                answered_at,
            )
        self.col.update_card(card)

    def leave_today_alone(
        self, card: Card, queue: int, siblings: dict[int, dict]
    ) -> None:
        """An answer of an earlier day neither hides its siblings today nor uses up today's limits."""
        from anki.cards import CardId  # noqa: PLC0415 - anki is imported late everywhere

        hidden = [
            CardId(cid)
            for cid, row in self.rows_of(card.nid).items()
            if row["queue"] == QUEUE_BURIED_BY_SCHEDULER
            and siblings[cid]["queue"] not in BURIED
        ]
        if hidden:
            self.col.sched.unbury_cards(hidden)
        self.give_back(card.did, queue)

    def give_back(self, did: int, queue: int) -> None:
        """Take one answer of a card in ``queue`` off today's count of its deck and the decks above."""
        from anki.decks import DeckId  # noqa: PLC0415 - anki is imported late everywhere

        new = int(queue == QUEUE_NEW)
        review = int(queue in {QUEUE_REVIEW, QUEUE_DAY_LEARNING})
        if not new and not review:
            return
        decks = [did]
        # With this preference on, extend_limits goes up the tree itself.
        if not self.col.get_config("applyAllParentLimits", False):
            decks += [parent["id"] for parent in self.col.decks.parents(DeckId(did))]
        for deck in decks:
            self.col._backend.extend_limits(
                deck_id=deck, new_delta=new, review_delta=review
            )

    # -- taking back -----------------------------------------------------------------------

    def scheduling_retract(self, cardId: str, reviewId: str, before: dict) -> dict:  # noqa: N803 - as above
        card = self.card(cardId)
        review = int(reviewId)
        row = self.db.first("select cid, usn from revlog where id = ?", review)
        if row is None:
            return self.recorded("absent", card)
        if row[0] != card.id or str(card.id) not in before["cards"]:
            raise ApiError(
                "invalidParams", "The review or the snapshot is another card's."
            )
        if self.last_review(card.id) != review:
            return self.recorded("answeredSince", card)
        if row[1] != -1:
            # A sync only ever adds reviews: taken away here it would stay everywhere else, and the
            # collections would no longer agree.
            return self.recorded("synced", card)
        with self.one_transaction(keep=True):
            self.put_back(card, review, before)
        return self.recorded("retracted", card)

    def put_back(self, card: Card, review: int, before: dict) -> None:
        from anki.cards import CardId  # noqa: PLC0415 - anki is imported late everywhere

        today = review // 1000 >= self.col.sched.day_cutoff - DAY
        old = before["cards"][str(card.id)]
        self.db.execute("delete from revlog where id = ?", review)
        self.db.execute(
            f"update cards set {', '.join(f'{name} = ?' for name in SCHEDULE)}, mod = ?, usn = -1 where id = ?",
            *(old[name] for name in SCHEDULE),
            int(time.time()),
            card.id,
        )
        for cid, row in self.rows_of(card.nid).items():
            was = before["cards"].get(str(cid))
            if (
                cid != card.id
                and was
                and row["queue"] == QUEUE_BURIED_BY_SCHEDULER
                and was["queue"] not in {*BURIED, QUEUE_SUSPENDED}
            ):
                self.col.sched.unbury_cards([CardId(cid)])
        if today:
            unburied = {NEW: QUEUE_NEW, REVIEW: QUEUE_REVIEW}.get(
                old["type"],
                QUEUE_LEARNING if old["due"] >= TIMESTAMP_FROM else QUEUE_DAY_LEARNING,
            )
            self.give_back(
                card.did, unburied if old["queue"] in BURIED else old["queue"]
            )
        elif old["queue"] in BURIED:
            self.col.sched.unbury_cards([card.id])  # burying ends with the day
        if not before["leech"] and self.note(card.nid).has_tag(LEECH):
            self.col.tags.bulk_remove([card.nid], LEECH)
