"""Small shared snapshots; concurrent browsers perform one refresh per interval."""
from copy import deepcopy
from threading import Lock, RLock
from time import monotonic
from config import config

_meta_lock = Lock()
_key_locks = {}
_entries = {}
_generation = 0


def _get_key_lock(key):
    with _meta_lock:
        lock = _key_locks.get(key)
        if lock is None:
            if len(_key_locks) > 512:
                _key_locks.clear()
            lock = RLock()
            _key_locks[key] = lock
        return lock


def snapshot(name, seconds, collect):
    key = (str(config.DATABASE_PATH), name)
    with _meta_lock:
        cached = _entries.get(key)
        if cached is not None and monotonic() - cached[0] < seconds:
            return deepcopy(cached[1])
    key_lock = _get_key_lock(key)
    with key_lock:
        with _meta_lock:
            gen_before = _generation
            cached = _entries.get(key)
            if cached is not None and monotonic() - cached[0] < seconds:
                return deepcopy(cached[1])
        value = collect()  # Failures are retried, never cached.
        with _meta_lock:
            # Only store if invalidate() wasn't called mid-computation, or store fresh result anyway
            if _generation == gen_before or key not in _entries:
                _entries[key] = (monotonic(), value)
            return deepcopy(value)


def invalidate():
    global _generation
    with _meta_lock:
        _generation += 1
        _entries.clear()
