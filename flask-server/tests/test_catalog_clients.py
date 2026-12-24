"""Provider construction must not prevent other catalog requests or sign-out."""
from concurrent.futures import ThreadPoolExecutor
import threading
from unittest.mock import Mock

from catalog_clients import CatalogClients


def test_stalled_public_session_does_not_block_other_workers():
    clients = CatalogClients(Mock())
    entered, release = threading.Event(), threading.Event()

    def blocked():
        entered.set()
        assert release.wait(5)
        return object()

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(clients.public, blocked)
        try:
            assert entered.wait(3)
            other = pool.submit(clients.public, object).result(timeout=2)
        finally:
            release.set()
        assert first.result() is not other
    assert clients.public(object) is clients.public(object)


def test_slow_account_cannot_block_a_second_account_or_restore_revoked_session(tmp_path):
    clients = CatalogClients(Mock())
    entered, release = threading.Event(), threading.Event()
    path = tmp_path / 'auth.json'
    path.write_text('fixture')
    creates = []
    clear = Mock()

    def create(auth):
        result = object()
        creates.append(result)
        if len(creates) == 1:
            entered.set()
            assert release.wait(5)
        return result

    def read(identity):
        return clients.account(identity, lambda _: path, create, clear)

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(read, 'a')
        try:
            assert entered.wait(3)
            other = pool.submit(read, 'b').result(timeout=2)
            assert pool.submit(read, 'b').result(timeout=2) is other
            pool.submit(clients.invalidate, 'a').result(timeout=2)
        finally:
            release.set()
        assert first.result() is creates[2]
        assert other is creates[1]
        assert first.result() is not creates[0]


def test_replacing_credentials_during_construction_discards_stale_client(tmp_path):
    path = tmp_path / 'auth'
    path.write_text('before')
    clients = CatalogClients(Mock())
    clear = Mock()
    seen = []

    def create(auth):
        seen.append(auth.read_text())
        if len(seen) == 1:
            replacement = tmp_path / 'replacement'
            replacement.write_text('after')
            replacement.replace(auth)
        return seen[-1]

    assert clients.account('a', lambda _: path, create, clear) == 'after'
    assert seen == ['before', 'after']
    assert clients.account('a', lambda _: path, create, clear) == 'after'
    assert len(seen) == 2
