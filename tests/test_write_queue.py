"""Many threads saving at once all get their turn (app/write_queue.py)."""
import threading
import time

import pytest

from app import write_queue
from app.extensions import db
from app.models import AuthAttempt


def add(kind):
    db.session.add(AuthAttempt(kind=kind, ip="192.0.2.1"))
    db.session.flush()  # the write transaction starts here


def test_writers_wait_for_each_other_and_not_for_sqlite(app, monkeypatch):
    """The second writer goes on right after the first commits. SQLite's own wait would look again only every 100 ms,
    or give up: here it isn't allowed to wait at all."""
    first_in, order = threading.Event(), []

    def no_waiting():
        db.session.execute(db.text("PRAGMA busy_timeout=0"))
        db.session.commit()

    def second(name):
        with app.app_context():
            no_waiting()
            first_in.wait(5)
            add(name)
            order.append(name)
            db.session.commit()

    with app.app_context():
        no_waiting()
        threads = [threading.Thread(target=second, args=(n,)) for n in "abcd"]
        [t.start() for t in threads]
        time.sleep(0.2)
        add("first")
        first_in.set()
        time.sleep(0.3)
        order.append("first")
        db.session.commit()
        [t.join(10) for t in threads]
        assert order[0] == "first" and sorted(order[1:]) == list("abcd")
        assert AuthAttempt.query.count() == 5


def test_the_turn_ends_whatever_happens(app):
    with app.app_context():
        add("x")
        assert write_queue._turn.locked()
        db.session.rollback()
        assert not write_queue._turn.locked()
        with pytest.raises(Exception):
            db.session.execute(db.text("INSERT INTO nowhere VALUES (1)"))
        db.session.rollback()
        assert not write_queue._turn.locked()
        add("y")
        db.session.connection().invalidate()  # a broken connection
        db.session.rollback()
        assert not write_queue._turn.locked()
        AuthAttempt.query.count()  # reading doesn't take a turn
        assert not write_queue._turn.locked()
        add("z")
    assert not write_queue._turn.locked()  # the end of a request
