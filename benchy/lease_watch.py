"""Stop local sandbox work when its durable lease has been revoked."""

from contextlib import contextmanager
from threading import Event, Thread
from typing import Any, Callable, Iterator


@contextmanager
def watch_lease(
    valid: Callable[[], bool], group: Callable[[], Any], destroy: Callable[[Any], None],
) -> Iterator[None]:
    stop = Event()

    def monitor() -> None:
        while not stop.is_set():
            try:
                if not valid():
                    current = group()
                    if current is not None:
                        destroy(current)
                        return
            except Exception:  # Retry a failed check or teardown until the owner exits.
                pass
            stop.wait(0.2)

    thread = Thread(target=monitor, name="benchy-lease-watch", daemon=True)
    thread.start()
    try:
        yield
    finally:
        stop.set()
        thread.join(timeout=2)
