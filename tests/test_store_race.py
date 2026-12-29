"""Ticket 4f841991: Taskwarrior 2.6 loses updates when two commands overlap,
so a run's `done` vanished while its annotation stayed. pu serialises every
command; this fails without that lock (21 of 24 lost when measured)."""

from __future__ import annotations

import threading

from conftest import requires_task


@requires_task
def test_concurrent_exports_do_not_undo_completions(store):
    uuids = [store.add(f"t{i}", kind="research") for i in range(8)]
    for u in uuids:
        store.claim(u)
    stop = threading.Event()

    def noise():
        while not stop.is_set():
            store.export("status:pending")

    def settle(u):
        store.annotate(u, "OUTCOME: done")
        store.complete(u)

    bg = [threading.Thread(target=noise) for _ in range(2)]
    workers = [threading.Thread(target=settle, args=(u,)) for u in uuids]
    for t in bg + workers:
        t.start()
    for t in workers:
        t.join()
    stop.set()
    for t in bg:
        t.join()
    assert [store.get(u).status for u in uuids] == ["completed"] * 8
