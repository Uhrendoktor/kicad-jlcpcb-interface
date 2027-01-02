"""Keep Tcl interpreter cycle collection on the GUI thread."""

from __future__ import annotations

import gc
import threading

_TK_GC_LOCK = threading.RLock()
_TK_GC_LEASES = 0
_TK_GC_WAS_ENABLED = False


def _acquire_tk_gc_lease() -> None:
    """Keep cyclic garbage collection on Tk's owning thread while a root lives."""
    global _TK_GC_LEASES, _TK_GC_WAS_ENABLED
    with _TK_GC_LOCK:
        if _TK_GC_LEASES == 0:
            _TK_GC_WAS_ENABLED = gc.isenabled()
            if _TK_GC_WAS_ENABLED:
                gc.disable()
        _TK_GC_LEASES += 1


def _release_tk_gc_lease() -> None:
    """Collect Tk cycles on the UI thread before restoring automatic collection."""
    global _TK_GC_LEASES, _TK_GC_WAS_ENABLED
    with _TK_GC_LOCK:
        if _TK_GC_LEASES <= 0:
            return
        _TK_GC_LEASES -= 1
        if _TK_GC_LEASES == 0:
            gc.collect()
            if _TK_GC_WAS_ENABLED:
                gc.enable()
            _TK_GC_WAS_ENABLED = False
