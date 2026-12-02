"""A test helper: the per-run limits of the housekeeper's delete batch are off by default (the run's time budget bounds a run); a test of the limit sets them for its own duration."""

from __future__ import annotations

import functools

from git_remote_seafile.blob import overlay_gc as gc


def limited(objects: "int | None" = None, nbytes: "int | None" = None):
    def wrap(test):
        @functools.wraps(test)
        def run(self):
            real = gc.BATCH_OBJECTS, gc.BATCH_BYTES
            gc.BATCH_OBJECTS, gc.BATCH_BYTES = objects, nbytes
            try:
                return test(self)
            finally:
                gc.BATCH_OBJECTS, gc.BATCH_BYTES = real
        return run
    return wrap
