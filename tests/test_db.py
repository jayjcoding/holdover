import psycopg
import pytest

from holdover import db


def test_two_versions_fit_in_the_database_during_a_deploy():
    one_version = db.WEB_CONNECTIONS + db.WORKER_CONNECTIONS
    assert 2 * one_version + 1 <= db.MOST_CONNECTIONS


def test_starting_waits_for_a_busy_database(database_url, monkeypatch):
    waits, connect = [], psycopg.connect

    def busy_twice(url):
        if len(waits) < 2:
            raise psycopg.OperationalError("max clients reached in session mode")
        return connect(url)

    monkeypatch.setattr(db.time, "sleep", waits.append)
    monkeypatch.setattr(db.psycopg, "connect", busy_twice)
    assert db.migrate(database_url) == []
    assert waits == [1, 2]


def test_starting_gives_up_in_the_end(monkeypatch):
    def never(url):
        raise psycopg.OperationalError("nobody there")

    monkeypatch.setattr(db, "KEEP_TRYING_S", 0)
    monkeypatch.setattr(db.psycopg, "connect", never)
    with pytest.raises(psycopg.OperationalError):
        db.migrate("postgresql://nowhere")
