"""Bounded per-account feed refreshes, independent of Flask request contexts."""
from collections import OrderedDict
from concurrent.futures import Future, TimeoutError
import logging
import threading
import time

from player_state import spawn

logger = logging.getLogger(__name__)


class FeedCache:
    """Serve a recent result immediately while one worker refreshes it.

    Only a cold reader waits. Active jobs are bounded separately from the LRU
    so eviction cannot start a second build for a busy account. A generation
    is the credential file stamp, or None for an anonymous feed.
    """

    def __init__(self, *, force_after, ttl=180, max_age=900, maxsize=64,
                 workers=4, wait=2, clock=time.monotonic):
        self.force_after, self.ttl, self.max_age = force_after, ttl, max_age
        self.maxsize, self.wait, self.clock = maxsize, wait, clock
        self._entries = OrderedDict()
        self._jobs = {}
        self._capacity = threading.BoundedSemaphore(workers)
        self._lock = threading.Lock()

    def drop(self, identity):
        with self._lock:
            self._entries.pop(identity, None)
            # The worker still releases its own capacity, but cannot publish.
            self._jobs.pop(identity, None)

    def read(self, identity, generation, build, *, force=False):
        """Return (value, stale). None indicates an unavailable cold result."""
        start = False
        with self._lock:
            now = self.clock()
            entry = self._entries.get(identity)
            value = None
            # Reverting to an older file must not resurrect a previous login.
            if entry and entry[0] != generation:
                del self._entries[identity]
                entry = None
            job = self._jobs.get(identity)
            if job and job[0] != generation:
                del self._jobs[identity]
                job = None
            if entry:
                self._entries.move_to_end(identity)
                _, saved, built, retry_after = entry
                if now - built < self.max_age:
                    value = saved
                if value is not None and now - built < (self.force_after if force else self.ttl):
                    return value, False
                if now < retry_after:
                    return value, True

            if not job:
                if not self._capacity.acquire(blocking=False):
                    return value, True
                job = self._jobs[identity] = (generation, Future())
                start = True
        if start:
            try:
                spawn(identity, self._refresh, args=(identity, job, build), name='feed-refresh')
            except RuntimeError:
                self._finish(identity, job, None)
                logger.exception('Could not start feed worker')
        if value is not None:
            return value, True
        try:
            value = job[1].result(timeout=self.wait)
            return value, value is None
        except TimeoutError:
            return None, True

    def _refresh(self, identity, job, build):
        result = None
        try:
            result = build()
        except Exception:
            logger.exception('Feed refresh failed')
        finally:
            self._finish(identity, job, result)

    def _finish(self, identity, job, result):
        generation, future = job
        with self._lock:
            if self._jobs.get(identity) is job:
                del self._jobs[identity]
                now = self.clock()
                if result is None:
                    old = self._entries.get(identity)
                    # Failures never extend the life of stale account data.
                    previous = old[1:3] if old and old[0] == generation else (None, now)
                    entry = (generation, *previous, now + 5)
                else:
                    entry = (generation, result, now, 0)
                self._entries[identity] = entry
                self._entries.move_to_end(identity)
                while len(self._entries) > self.maxsize:
                    self._entries.popitem(last=False)
            else:
                result = None
            self._capacity.release()
        future.set_result(result)
