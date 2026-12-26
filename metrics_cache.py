"""Small shared snapshots; concurrent browsers perform one refresh per interval."""
from copy import deepcopy
from threading import Lock, RLock, Thread
from time import monotonic
from config import config

_meta_lock = Lock()
_key_locks = {}
_entries = {}
_refreshing = set()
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


def refresh(name, collect):
    """Synchronously recomputes and stores a fresh snapshot (used by background warmer)."""
    key = (str(config.DATABASE_PATH), name)
    key_lock = _get_key_lock(key)
    with key_lock:
        with _meta_lock:
            gen_before = _generation
        value = collect()
        with _meta_lock:
            if _generation == gen_before:
                _entries[key] = (monotonic(), value)
            return deepcopy(value)


def _spawn_background_refresh(key, name, collect):
    with _meta_lock:
        if key in _refreshing:
            return
        _refreshing.add(key)

    def _worker():
        try:
            refresh(name, collect)
        except Exception:
            pass
        finally:
            with _meta_lock:
                _refreshing.discard(key)

    Thread(target=_worker, name=f"metrics-swr-{name}", daemon=True).start()


def snapshot(name, seconds, collect, stale_seconds=0):
    key = (str(config.DATABASE_PATH), name)
    now = monotonic()
    with _meta_lock:
        cached = _entries.get(key)
        if cached is not None:
            age = now - cached[0]
            if age < seconds:
                return deepcopy(cached[1])
            if stale_seconds > seconds and age < stale_seconds:
                result = deepcopy(cached[1])
                should_refresh = key not in _refreshing
            else:
                result = None
                should_refresh = False
        else:
            result = None
            should_refresh = False
    if result is not None:
        if should_refresh:
            _spawn_background_refresh(key, name, collect)
        return result
    key_lock = _get_key_lock(key)
    with key_lock:
        with _meta_lock:
            gen_before = _generation
            cached = _entries.get(key)
            if cached is not None and monotonic() - cached[0] < seconds:
                return deepcopy(cached[1])
        value = collect()  # Failures are retried, never cached.
        with _meta_lock:
            if _generation == gen_before or key not in _entries:
                _entries[key] = (monotonic(), value)
            return deepcopy(value)


def invalidate():
    global _generation
    with _meta_lock:
        _generation += 1
        _entries.clear()
        _refreshing.clear()
