"""WzStore: every WZ 2025 query, built on a ``Database``.

The core :class:`database.connection.Database` has no WZ attribute: WZ code
builds ``WzStore(db)`` itself, so the WZ tables stay a plugin of the core
schema. A store holds no connection of its own; it works through
``db.connection`` and ``db.write_lock`` like every repository.
"""

from __future__ import annotations

from database.wz.batch_jobs import WzBatchJobs
from database.wz.codes import WzCodeReads
from database.wz.contacts import WzContacts
from database.wz.queues import WzQueueReads
from database.wz.runs import WzRunsResults
from database.wz.service import WzServiceLocks


class WzStore(
    WzQueueReads,
    WzRunsResults,
    WzCodeReads,
    WzContacts,
    WzBatchJobs,
    WzServiceLocks,
):
    """The WZ 2025 tables of one ``Database``: ``WzStore(db)``.

    One class split by sub-domain into mixins over
    :class:`database.wz.base.WzStoreBase` (constants and shared helpers):
    queues (:mod:`database.wz.queues`), runs and results
    (:mod:`database.wz.runs`), code reads (:mod:`database.wz.codes`),
    contacts (:mod:`database.wz.contacts`), batch jobs
    (:mod:`database.wz.batch_jobs`), run locks and the service row
    (:mod:`database.wz.service`).
    """
