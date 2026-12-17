---
name: pyqt6
description: Use when writing or reviewing PyQt6 code — UI components, workers, signals, threading. Enforces the project's MVC layers and Qt threading rules.
---

# PyQt6 rules for Lead Campaign Platform

Layers: `ui → controllers → workers → …` (import-linter). UI files hold no
business logic and never call a repository (`db.<domain>.…`) or run SQL: they
go through a controller (`test/test_ui_db_boundary.py`).

## Threading — the cardinal rule

**Workers never touch the UI.** A worker talks to the UI only through Qt
signals; widgets are created and changed on the GUI thread only.

## Workers: subclass `WorkerBase`

`workers/worker_base.py` owns the lifecycle plumbing:

- `stop()` clears `_running`; `is_stopped` reads it. Long loops check it.
- `_sleep(seconds)` wakes every 200 ms, so Stop is honoured inside a delay.
- **Never define a signal named `finished`**: it shadows `QThread.finished`,
  the only reliable "the thread has stopped" signal. Name the completion
  signal for its domain (`finished_stats`, `done`, `export_finished`).

```python
from PyQt6.QtCore import pyqtSignal

from workers.worker_base import OwnConnectionError, WorkerBase


class CheckWorker(WorkerBase):
    """Checks the given companies in the background."""

    progress = pyqtSignal(int, int)          # current, total
    log_line = pyqtSignal(str)
    finished_stats = pyqtSignal(dict)        # never `finished`

    def __init__(self, company_ids: list[int], db) -> None:
        super().__init__()
        self._ids = company_ids
        self._shared_db = db                 # lives on the GUI thread: only its config is read

    def run(self) -> None:
        try:
            db = self.open_own_db(self._shared_db)   # this thread's own connection
        except OwnConnectionError as exc:
            self.finished_stats.emit({"error": str(exc)})
            return
        checked = 0
        try:
            for company_id in self._ids:
                if self.is_stopped:
                    break
                ...                                  # repository calls on `db`
                checked += 1
                self.progress.emit(checked, len(self._ids))
            self.finished_stats.emit({"checked": checked})
        finally:
            db.disconnect()
```

- A psycopg2 connection belongs to the thread that opened it: a worker opens
  its own (`open_own_db`, which raises instead of falling back to the shared
  one) and closes it in a `finally`.
- Workers are stateless where possible: they receive data and emit results.
- Every AI call takes the run's `Gate` so Stop and Pause reach the waits
  (see the `llm` skill).

## Starting and releasing a worker

```python
from workers.worker_base import wait_and_release

worker = CheckWorker(ids, self._db)
worker.progress.connect(self.view.on_progress)
worker.finished_stats.connect(self._on_done)
wait_and_release(worker, lambda: setattr(self, "_worker", None))  # before start()
self._worker = worker
worker.start()
```

`wait_and_release` ties disposal to the built-in `QThread.finished`, so the
last reference is dropped only after `run()` has returned ("QThread:
Destroyed while thread is still running" cannot happen).

Short reads that must not block the UI (dashboard numbers) run through
`workers/async_runner.py` (`AsyncRunner`) on the shared thread pool.

## i18n — every UI string is translated

```python
from shared.i18n import tr
from shared.i18n_keys import K

button = QPushButton(tr(K.sending.preview), parent=self)     # ✅
button = QPushButton("Preview")                              # ❌ hardcoded text
```

Keys live in `translations/de.json` and `translations/en.json`; after editing
them run `python scripts/gen_i18n_keys.py` (the generated `shared/i18n_keys.py`
is never edited by hand).

## UI component rules

- Pass a parent for widgets so Qt owns their lifetime.
- Disable the controls a running job would conflict with, and enable them
  again when its completion signal arrives.
- Settings are typed: read `config.settings.<section>.<field>` where used;
  change them on the GUI thread and save with `save_settings(self, config)`.

## Common mistakes

- `QApplication.processEvents()` inside a worker — use signals.
- Mutable state shared between a worker and the UI without a lock.
- Using the GUI thread's database connection from a worker.
- A custom `finished` signal on a `QThread` subclass.
- Hardcoded UI strings.
