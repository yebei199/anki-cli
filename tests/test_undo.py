"""Undo markers: writes asked for ``undoMark`` report the step they put on top of the undo stack, and
collection.undo with ``expect`` undoes only that step. Both happen inside the one
collection-thread task of the call, so another client's write cannot come between."""

import threading
import time

import pytest
from conftest import Client, RpcFailure


def notes(client: Client, count: int = 3) -> list[dict]:
    client.rpc('decks.create', name='Undo')
    return [
        client.rpc(
            'notes.create',
            noteType={'name': 'Basic'},
            deck={'name': 'Undo'},
            fields={'Front': f'u{i}', 'Back': 'b'},
        )
        for i in range(count)
    ]


def top(client: Client) -> dict:
    return {
        'label': client.rpc('collection.undoStatus')[
            'undo'
        ],
        'modifiedAt': client.rpc('collection.info')[
            'modifiedAt'
        ],
    }


def tick() -> None:
    time.sleep(
        0.005
    )  # the collection's modification time has millisecond resolution


def test_writes_return_the_step_they_made(
    client: Client,
) -> None:
    made = notes(client)
    cards = [n['cardIds'][0] for n in made]
    prediction = client.rpc(
        'scheduling.predict', cardId=cards[0]
    )
    tick()
    answered = client.rpc(
        'scheduling.answer',
        cardId=cards[0],
        rating='good',
        stateToken=prediction['stateToken'],
        undoMark=True,
    )
    assert answered['undoMark'] == {
        'label': 'Answer Card',
        'modifiedAt': top(client)['modifiedAt'],
    }
    assert answered['reviewId'] and answered['scheduling']
    tick()
    buried = client.rpc(
        'cards.bury', ids=[cards[1]], undoMark=True
    )
    assert buried['changedCount'] == 1 and buried[
        'undoMark'
    ] == top(client)
    assert buried['undoMark']['label'] == 'Bury'
    tick()
    flagged = client.rpc(
        'cards.setFlags',
        ids=[cards[2]],
        flag=3,
        undoMark=True,
    )['items'][0]['result']
    assert flagged == {
        'changed': True,
        'undoMark': top(client),
    }
    tick()
    suspended = client.rpc(
        'cards.setSuspended',
        ids=[cards[2], cards[0]],
        suspended=True,
        undoMark=True,
    )['items']
    first, second = (item['result'] for item in suspended)
    assert second == {
        'changed': True,
        'undoMark': top(client),
    }
    assert (
        first['changed']
        and first['undoMark']['label'] == 'Suspend'
    )
    assert (
        first['undoMark']['modifiedAt']
        < second['undoMark']['modifiedAt']
    )  # one step per card


def test_unchanged_writes_have_no_step(
    client: Client,
) -> None:
    card = notes(client, 1)[0]['cardIds'][0]
    client.rpc(
        'cards.setSuspended', ids=[card], suspended=True
    )
    before = top(client)
    again = client.rpc(
        'cards.setSuspended',
        ids=[card],
        suspended=True,
        undoMark=True,
    )['items'][0]['result']
    assert again == {'changed': False, 'undoMark': None}
    assert client.rpc(
        'cards.setFlags', ids=[card], flag=0, undoMark=True
    )['items'][0]['result'] == {
        'changed': False,
        'undoMark': None,
    }
    assert client.rpc(
        'cards.bury', ids=[card], undoMark=True
    ) == {
        'changedCount': 0,
        'undoMark': None,
    }  # suspended: skipped
    assert top(client) == before


def test_undo_with_expect_undoes_the_marked_steps_in_turn(
    client: Client,
) -> None:
    cards = [n['cardIds'][0] for n in notes(client, 2)]
    tick()
    first = client.rpc(
        'cards.setFlags',
        ids=[cards[0]],
        flag=1,
        undoMark=True,
    )['items'][0]['result']['undoMark']
    tick()
    second = client.rpc(
        'cards.bury', ids=[cards[1]], undoMark=True
    )['undoMark']
    assert client.operation(
        'collection.undo', expect=second
    ) == {'label': 'Bury', 'changed': True}
    assert client.operation(
        'collection.undo', expect=first
    ) == {'label': 'Set Flag', 'changed': True}
    assert (
        client.rpc('cards.get', id=cards[0])['flags'] == 0
    )
    assert (
        client.rpc('collection.undoStatus')['undo']
        == 'Add Note'
    )


def test_undo_with_expect_refuses_another_step(
    client: Client,
) -> None:
    cards = [n['cardIds'][0] for n in notes(client, 1)]
    tick()
    mine = client.rpc(
        'cards.setFlags',
        ids=[cards[0]],
        flag=2,
        undoMark=True,
    )['items'][0]['result']['undoMark']
    tick()
    client.rpc(
        'notes.create',
        noteType={'name': 'Basic'},
        deck={'name': 'Undo'},
        fields={'Front': 'other'},
    )
    now = top(client)
    error = client.rpc_error('collection.undo', expect=mine)
    assert error['data']['type'] == 'conflict'
    assert (
        error['data']['details'] == now
        and now['label'] == 'Add Note'
    )
    assert top(client) == now  # nothing undone
    # Same label, later step: the modification time tells them apart.
    tick()
    other = client.rpc(
        'cards.setFlags',
        ids=[cards[0]],
        flag=4,
        undoMark=True,
    )['items'][0]['result']['undoMark']
    error = client.rpc_error(
        'collection.undo',
        expect={
            'label': 'Set Flag',
            'modifiedAt': mine['modifiedAt'],
        },
    )
    assert error['data']['details'] == other
    assert (
        client.rpc('cards.get', id=cards[0])['flags'] == 4
    )


def test_undo_with_expect_on_an_empty_stack(
    client: Client,
) -> None:
    expect = {
        'label': 'Answer Card',
        'modifiedAt': '2026-01-01T00:00:00.000Z',
    }
    error = client.rpc_error(
        'collection.undo', expect=expect
    )
    assert (
        error['data']['type'] == 'conflict'
        and error['data']['details']['label'] is None
    )
    with pytest.raises(RpcFailure) as failure:
        client.operation('collection.undo')
    assert failure.value.kind == 'invalidState'


def test_expect_is_validated(client: Client) -> None:
    for expect in (
        {'label': 'Bury'},
        {'label': '', 'modifiedAt': 'x'},
        {'label': 'Bury', 'modifiedAt': 'x', 'y': 1},
    ):
        assert (
            client.rpc_error(
                'collection.undo', expect=expect
            )['data']['type']
            == 'invalidParams'
        )


def test_results_are_unchanged_unless_asked(
    client: Client,
) -> None:
    card = notes(client, 1)[0]['cardIds'][0]
    prediction = client.rpc(
        'scheduling.predict', cardId=card
    )
    assert 'undoMark' not in client.rpc(
        'scheduling.answer',
        cardId=card,
        rating='good',
        stateToken=prediction['stateToken'],
    )
    assert client.rpc('cards.setFlags', ids=[card], flag=1)[
        'items'
    ][0]['result'] == {'changed': True}
    assert client.rpc(
        'cards.setSuspended', ids=[card], suspended=True
    )['items'][0]['result'] == {'changed': True}
    assert client.rpc('cards.bury', ids=[card]) == {
        'changedCount': 0
    }


def test_the_mark_is_the_callers_step_while_others_write(
    client: Client,
) -> None:
    """Another client adding notes all along never shows up in a flag write's mark."""

    cards = [n['cardIds'][0] for n in notes(client, 1)]
    stop = threading.Event()

    def other() -> None:
        while not stop.is_set():
            client.rpc(
                'notes.create',
                noteType={'name': 'Basic'},
                deck={'name': 'Undo'},
                fields={'Front': f'o{time.time_ns()}'},
            )

    writer = threading.Thread(target=other)
    writer.start()
    try:
        marks = [
            client.rpc(
                'cards.setFlags',
                ids=cards,
                flag=1 + i % 2,
                undoMark=True,
            )['items'][0]['result']['undoMark']
            for i in range(20)
        ]
    finally:
        stop.set()
        writer.join()
    assert {m['label'] for m in marks} == {'Set Flag'}
