"""Bounded per-worker catalog sessions with revocable account credentials."""
import collections
import os
import threading
import time


class BoundedCache:
    """Thread-safe LRU cache with a hard size cap.

    The YTMusic client caches are keyed by thread id because ytmusicapi's
    requests.Session is not safe to share across threads. Waitress's worker
    threads are reused, so their entries stay warm -- but the per-play daemon
    threads (metadata lookup, radio refresh, prewarm, history push) arrive
    with a fresh thread id on every spawn, and an unbounded dict would grow
    forever while each new entry pays a fresh auth handshake. LRU eviction
    caps the memory without evicting the busy threads' clients.
    """
    def __init__(self, metrics, maxsize=32, name="client_cache"):
        self._name = name
        self._metrics = metrics
        self._data = collections.OrderedDict()
        self._maxsize = maxsize
        self._lock = threading.Lock()

    def get(self, key, max_age=None):
        with self._lock:
            expired = max_age is not None and key in self._data and time.time() - self._data[key][0] >= max_age
            if expired: self._data.pop(key, None)
            self._metrics.cache(self._name, key in self._data, item=key, reason='expired' if expired else 'lookup')
            if key in self._data:
                self._data.move_to_end(key)
                return self._data[key]
            return None

    def set(self, key, value):
        with self._lock:
            self._data[key] = value
            self._data.move_to_end(key)
            if len(self._data) > self._maxsize:
                self._data.popitem(last=False)

    def drop(self, predicate):
        """Evict entries matching predicate(key). Used to forget one identity."""
        with self._lock:
            for key in [k for k in self._data if predicate(k)]:
                self._data.pop(key, None)

    def clear(self):
        with self._lock:
            self._data.clear()


def credential_stamp(path):
    if not path:
        return None
    try:
        stat = os.stat(path)
        return stat.st_ino, stat.st_mtime_ns
    except OSError:
        return None


class CatalogClients:
    """Keep provider initialization outside the locks used by unrelated callers."""

    def __init__(self, metrics):
        self._public = BoundedCache(metrics, name="public_ytmusic_clients")
        self._accounts = BoundedCache(metrics, name="account_ytmusic_clients")
        self._lock = threading.Lock()
        self._epochs = {}

    def public(self, create):
        # Each live thread exclusively owns its key. No shared creation lock.
        key = threading.get_ident()
        client = self._public.get(key)
        if client is None:
            client = create()
            self._public.set(key, client)
        return client

    def invalidate(self, identity):
        with self._lock:
            self._epochs.pop(identity, None)
            self._accounts.drop(lambda key: key[0] == identity)

    def account(self, identity, auth_file, create, clear_likes):
        key = (identity, threading.get_ident())
        # An explicit sign-out can happen even if the file stamp stays the
        # same. A distinct epoch lets us fence a blocked constructor as well.
        for _ in range(2):
            with self._lock:
                previous = self._epochs.get(identity)
            path = auth_file(identity)
            stamp = (path, credential_stamp(path))
            with self._lock:
                epoch = self._epochs.get(identity)
                if epoch is not previous and (epoch is None or epoch[0] != stamp):
                    continue
                if epoch is None or epoch[0] != stamp:
                    self._accounts.drop(lambda item: item[0] == identity)
                    self._epochs[identity] = epoch = (stamp, object())
                    if previous is not None or path:
                        clear_likes(identity)
                client = self._accounts.get(key)
                if client is not None:
                    return client

            client = create(path)
            if credential_stamp(path) != stamp[1]:
                continue
            with self._lock:
                if self._epochs.get(identity) is epoch:
                    self._accounts.set(key, client)
                    return client
        raise RuntimeError("YouTube credentials changed during session initialization")
