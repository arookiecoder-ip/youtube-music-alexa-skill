"""Deterministic concurrency, credentials and capacity checks for feed builds."""
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from unittest.mock import Mock

import pytest
import player_state
from feed_cache import FeedCache


def test_stale_reads_never_wait_or_trigger_duplicate_builds():
    now = [0]
    cache = FeedCache(force_after=60, clock=lambda: now[0])
    entered, release = Event(), Event()

    def refresh():
        entered.set()
        assert release.wait(5)
        return ['updated', player_state.current()]

    build = Mock(side_effect=refresh)
    assert cache.read('user:a', 1, lambda: ['first']) == (['first'], False)
    now[0] = 59
    assert cache.read('user:a', 1, build, force=True) == (['first'], False)
    build.assert_not_called()
    now[0] = 60
    try:
        assert cache.read('user:a', 1, build, force=True) == (['first'], True)
        assert entered.wait(2)
        pending = cache._jobs['user:a'][1]
        for _ in range(20):
            assert cache.read('user:a', 1, build, force=True) == (['first'], True)
        assert cache.read('user:b', 1, player_state.current) == ('user:b', False)
        build.assert_called_once()
    finally:
        release.set()
    assert pending.result(2) == ['updated', 'user:a']
    assert cache.read('user:a', 1, build, force=True) == (['updated', 'user:a'], False)


def test_cold_timeout_and_capacity_are_bounded_across_users():
    cache = FeedCache(force_after=30, wait=0.01, workers=1)
    release = Event()
    build = Mock(side_effect=lambda: release.wait(5))
    try:
        assert cache.read('user:a', 1, build) == (None, True)
        pending = cache._jobs['user:a'][1]
        assert cache.read('user:a', 1, build) == (None, True)
        assert cache.read('user:b', 1, build) == (None, True)
        build.assert_called_once()
    finally:
        release.set()
    assert pending.result(2) is True
    assert cache.read('user:b', 1, lambda: 'ready') == ('ready', False)


@pytest.mark.parametrize('new_generation', [1, 2])
def test_old_workers_cannot_publish_after_reconnect_or_explicit_drop(new_generation):
    cache = FeedCache(force_after=30)
    entered, release = Event(), Event()

    def old_account():
        entered.set()
        assert release.wait(5)
        return 'private'

    with ThreadPoolExecutor(1) as pool:
        first = pool.submit(cache.read, 'user:a', 1, old_account)
        try:
            assert entered.wait(2)
            if new_generation == 1:
                cache.drop('user:a')
            assert cache.read('user:a', new_generation, lambda: 'other') == ('other', False)
        finally:
            release.set()
        assert first.result(2)[0] is None
    assert cache.read('user:a', new_generation, old_account)[0] == 'other'


def test_failed_builds_back_off_without_renewing_expired_private_data():
    now = [0]
    cache = FeedCache(force_after=1, ttl=2, max_age=3, clock=lambda: now[0])
    failure = Mock(side_effect=OSError('provider offline'))
    assert cache.read('user:a', 1, lambda: 'saved')[0] == 'saved'
    now[0] = 4
    for _ in range(3):
        assert cache.read('user:a', 1, failure)[0] is None
    failure.assert_called_once()
    now[0] = 9
    assert cache.read('user:a', 1, lambda: 'recovered') == ('recovered', False)
    assert cache.read('user:a', None, lambda: 'anonymous') == ('anonymous', False)
