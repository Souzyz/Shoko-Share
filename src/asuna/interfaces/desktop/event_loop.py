"""Qt loop with asyncio's asynchronous-generator lifetime contract.

qasync 0.28.0 drives Qt's exec() rather than BaseEventLoop.run_forever(),
omitting the async-generator hooks that the standard implementation installs.
HTTP streams stopped before EOF can otherwise be finalized synchronously by GC,
even though their cleanup must await. Keep that cleanup on its owning loop.
"""
import sys

import qasync


class QtEventLoop(qasync.QEventLoop):
    """Same constructor/context-manager API as qasync.QEventLoop.

    Hooks are thread-local and restored even if the loop fails. Python's base
    loop tracks generators in its existing weak set and schedules finalization;
    we do not replace HTTP internals or keep a second registry.
    """

    def run_forever(self):
        previous = sys.get_asyncgen_hooks()
        try:
            sys.set_asyncgen_hooks(firstiter=self._asyncgen_firstiter_hook,
                                   finalizer=self._asyncgen_finalizer_hook)
            return super().run_forever()
        finally:
            sys.set_asyncgen_hooks(*previous)

    def close(self):
        if self.is_running():
            # Preserve qasync's prohibition on closing a running loop.
            return super().close()
        if self.is_closed():
            return
        try:
            if self._asyncgens:
                self.run_until_complete(self.shutdown_asyncgens())
        finally:
            super().close()
