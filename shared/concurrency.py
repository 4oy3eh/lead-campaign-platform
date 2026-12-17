#!/usr/bin/env python3
"""Generic concurrency helpers shared across workers (no Qt, no domain logic)."""
from __future__ import annotations


def iter_completed_windowed(pool, items, submit_fn, window: int):
    """Submit *items* to *pool* with a bounded in-flight window; yield futures.

    A plain ``[pool.submit(...) for item in items]`` keeps EVERY future — and
    therefore every result object — referenced until the run ends. At 100K+
    companies that is gigabytes of retained outcomes. This generator keeps at
    most *window* futures alive; completed ones are yielded and dropped.

    Args:
        pool: ThreadPoolExecutor.
        items: Iterable of work items.
        submit_fn: Called as ``submit_fn(item)``, must return a Future.
        window: Max futures in flight (e.g. ``workers * 4``).

    Yields:
        Completed futures, unordered.
    """
    from concurrent.futures import FIRST_COMPLETED, wait

    pending: set = set()
    for item in items:
        pending.add(submit_fn(item))
        if len(pending) >= window:
            done, pending = wait(pending, return_when=FIRST_COMPLETED)
            yield from done
    while pending:
        done, pending = wait(pending, return_when=FIRST_COMPLETED)
        yield from done
