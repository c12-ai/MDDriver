"""MDDriver regression tests."""

from typing import TypeVar

_T = TypeVar("_T")


def required(value: _T | None) -> _T:
    """Fail at the first missing test fixture or result."""
    if value is None:
        raise AssertionError("Expected a configured fixture or a result")
    return value
