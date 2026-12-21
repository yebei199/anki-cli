"""decks.reviewable: what a deck hands out for review now, read for any deck without selecting it.

Each case builds a real collection and holds the method to one invariant: ``count`` (read without
selecting the deck) is exactly how many learning and review cards Anki's own queue hands out once
the deck is selected, and ``cards`` are those, in the queue's order."""

import time
from collections.abc import Callable
from typing import Any

from conftest import Client

from ankicli.app import App

Server = tuple[Client, App]


def notes(
    client: Client, deck: str, count: int
) -> list[str]:
    client.rpc('decks.create', name=deck)
    made = [
        client.rpc(
            'notes.create',
            noteType={'name': 'Basic'},
            deck={'name': deck},
            fields={'Front': f'{deck} {i}', 'Back': 'b'},
        )
        for i in range(count)
    ]
    return [note['cardIds'][0] for note in made]


def on_collection(
    app: App, fn: Callable[[Any], Any]
) -> Any:  # noqa: ANN401 - whatever fn returns
    return app.profiles.host(None).run(fn)


def review(app: App, card: str, days_ago: int) -> None:
    """Make a card a review card due `days_ago` days before today."""

    def run(col: Any) -> None:  # noqa: ANN401 - anki's Collection
        col.db.execute(
            'update cards set type=2, queue=2, ivl=10, factor=2500, reps=3, due=?, mod=? where id=?',
            col.sched.today - days_ago,
            int(time.time()),
            int(card),
        )

    on_collection(app, run)


def learning(app: App, card: str, in_seconds: int) -> None:
    """Make a card an intraday learning card due `in_seconds` from now."""

    def run(col: Any) -> None:  # noqa: ANN401 - anki's Collection
        col.db.execute(
            'update cards set type=1, queue=1, left=1, reps=1, due=?, mod=? where id=?',
            int(time.time()) + in_seconds,
            int(time.time()),
            int(card),
        )

    on_collection(app, run)


def check(
    client: Client, deck: str
) -> tuple[dict, list[str]]:
    """The invariant: the count read without selecting equals what the selected deck hands out."""
    before = client.rpc(
        'decks.reviewable', deck={'name': deck}
    )
    assert 'cards' not in before
    client.rpc('decks.setCurrent', deck={'name': deck})
    after = client.rpc(
        'decks.reviewable',
        deck={'name': deck},
        fetchLimit=1000,
    )
    assert (
        len(after['cards'])
        == before['count']
        == after['count']
    )
    assert before['overdue'] <= before['count']
    return before, after['cards']


def test_overdue_only_in_another_deck(
    server: Server,
) -> None:
    client, app = server
    notes(client, 'Main', 3)
    for card in notes(client, 'Other', 2):
        review(app, card, 3)
    counted, cards = check(client, 'Main')
    assert (
        counted['count'],
        counted['overdue'],
        cards,
    ) == (0, 0, [])
    other, _ = check(client, 'Other')
    assert (other['count'], other['overdue']) == (2, 2)


def test_review_limit_reached(server: Server) -> None:
    client, app = server
    for card in notes(client, 'Main', 2):
        review(app, card, 3)
    client.rpc(
        'decks.setLimits',
        deck={'name': 'Main'},
        limits={'reviewToday': 0},
    )
    counted, cards = check(client, 'Main')
    assert (
        counted['count'],
        counted['overdue'],
        cards,
    ) == (0, 0, [])


def test_subdeck_at_its_limit(server: Server) -> None:
    client, app = server
    for card in notes(client, 'Main::EN', 2):
        review(app, card, 3)
    client.rpc(
        'decks.setLimits',
        deck={'name': 'Main::EN'},
        limits={'reviewToday': 0},
    )
    counted, cards = check(client, 'Main')
    assert (counted['count'], cards) == (0, [])


def test_only_new_cards(server: Server) -> None:
    client, _ = server
    notes(client, 'Main', 5)
    counted, cards = check(client, 'Main')
    assert (counted['count'], cards) == (0, [])
    assert (
        client.rpc(
            'decks.getCounts', deck={'name': 'Main'}
        )['new']
        == 5
    )


def test_learning_card_due_later_today(
    server: Server,
) -> None:
    client, app = server
    later, soon = notes(client, 'Main', 2)
    learning(app, later, 3 * 3600)
    counted, cards = check(client, 'Main')
    assert (counted['count'], cards) == (0, [])
    learning(app, soon, -60)
    counted, cards = check(client, 'Main')
    assert (counted['count'], cards) == (1, [soon])


def test_one_of_two_overdue_is_handed_out(
    server: Server,
) -> None:
    client, app = server
    lesser, greater = notes(client, 'Main', 2)
    review(app, lesser, 2)
    review(app, greater, 5)
    client.rpc(
        'decks.setLimits',
        deck={'name': 'Main'},
        limits={'reviewToday': 1},
    )
    counted, cards = check(client, 'Main')
    assert (
        counted['count'],
        counted['overdue'],
        cards,
    ) == (1, 1, [greater])


def test_due_today_is_not_overdue(server: Server) -> None:
    client, app = server
    today, overdue = notes(client, 'Main', 2)
    review(app, today, 0)
    review(app, overdue, 1)
    counted, cards = check(client, 'Main')
    assert (counted['count'], counted['overdue']) == (2, 1)
    assert cards[0] == overdue


def test_new_cards_ahead_in_the_queue(
    server: Server,
) -> None:
    client, app = server
    cards = notes(client, 'Main', 30)
    review(app, cards[-1], 1)
    client.rpc(
        'deckPresets.update',
        preset={'id': '1'},
        settings={'newMix': 'beforeReviews'},
    )
    client.rpc('decks.setCurrent', deck={'name': 'Main'})
    assert (
        client.rpc('scheduling.getQueue', fetchLimit=2)[
            'cards'
        ][0]['queue']
        == 'new'
    )
    counted, handed = check(client, 'Main')
    assert (counted['count'], handed) == (1, [cards[-1]])
    one = client.rpc(
        'decks.reviewable',
        deck={'name': 'Main'},
        fetchLimit=1,
    )
    assert one['cards'] == [cards[-1]]


def test_reads_without_writing(server: Server) -> None:
    client, app = server
    for card in notes(client, 'Main', 2):
        review(app, card, 3)
    notes(client, 'Other', 1)
    client.rpc('decks.setCurrent', deck={'name': 'Other'})

    def mark() -> tuple:
        return (
            client.rpc('collection.undoStatus'),
            client.rpc('config.get', key='curDeck'),
            on_collection(app, lambda col: col.mod),
        )

    before = mark()
    assert (
        client.rpc(
            'decks.reviewable', deck={'name': 'Main'}
        )['count']
        == 2
    )
    assert mark() == before
    # cards need the deck selected; it never selects one
    failure = client.rpc_error(
        'decks.reviewable',
        deck={'name': 'Main'},
        fetchLimit=2,
    )
    assert failure['data']['type'] == 'invalidState'
    assert mark() == before
