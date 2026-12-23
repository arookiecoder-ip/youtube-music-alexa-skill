"""Live SQLite migrations and repeated polling without redundant schema work."""
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock
import sqlite3
import pytest
from jam_rooms import JamRooms
from jam_members import JamMembers
from server_storage import connect, initialize, SchemaReady


def test_parallel_migration_of_legacy_database_preserves_room(tmp_path):
    path = tmp_path / 'legacy.db'
    with connect(path) as db:
        db.execute('CREATE TABLE jam_tokens(token TEXT PRIMARY KEY, created_at REAL)')
        db.execute("INSERT INTO jam_tokens VALUES('previous', 1)")
    with ThreadPoolExecutor(4) as pool:
        list(pool.map(lambda _: initialize(lambda: connect(path)), range(8)))
    members = JamMembers(lambda: connect(path))
    assert members.resolve('previous') == 'previous'
    assert members.rotate('previous', 'previous')
    assert members.resolve('previous') is None


def test_failed_schema_is_retried_then_coalesced_under_contention():
    initialize_once = Mock(side_effect=[sqlite3.OperationalError(), None])
    ensure = SchemaReady(initialize_once, lambda: 'database')
    with pytest.raises(sqlite3.OperationalError):
        ensure()
    with ThreadPoolExecutor(4) as pool:
        list(pool.map(lambda _: ensure(), range(25)))
    assert initialize_once.call_count == 2


@pytest.mark.parametrize('repository', [JamRooms, JamMembers])
def test_hot_polling_skips_schema_connections_until_database_switch(tmp_path, repository):
    selected = [tmp_path / 'one.db']
    database = Mock(side_effect=lambda: connect(selected[0]))
    service = repository(database, schema_key=lambda: selected[0])
    for _ in range(20):
        service.ensure()
    assert database.call_count == 1
    selected[0] = tmp_path / 'two.db'
    service.ensure()
    assert database.call_count == 2
