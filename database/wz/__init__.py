"""WZ 2025 storage: ``WzStore(db)``, its busy error, scopes and the code store.

See README.md in this folder.
"""

from database.wz.base import WZBusyError
from database.wz.store import WzStore

__all__ = ["WZBusyError", "WzStore"]
