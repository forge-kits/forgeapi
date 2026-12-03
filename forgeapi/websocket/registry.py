"""The set of open connections of one controller class (one process only, see ``WebSocketController``)."""
from collections.abc import Iterator
from typing import Generic, TypeVar

T = TypeVar("T")


class ConnectionRegistry(Generic[T]):
    """Open connections of a controller class.

    Iterating returns a snapshot, so a connection may be added or removed while a
    broadcast is walking the registry.
    """

    def __init__(self) -> None:
        self._items: set[T] = set()

    def add(self, item: T) -> None:
        self._items.add(item)

    def discard(self, item: T) -> None:
        self._items.discard(item)

    def __iter__(self) -> Iterator[T]:
        return iter(tuple(self._items))

    def __len__(self) -> int:
        return len(self._items)

    def __contains__(self, item: object) -> bool:
        return item in self._items
