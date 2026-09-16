from typing import FrozenSet, Set

ACTION_STATUSES: FrozenSet[str] = frozenset(
    {
        "proposed",
        "confirmed",
        "running",
        "succeeded",
        "failed",
        "cancelled",
        "expired",
    }
)

_ALLOWED_TRANSITIONS: dict[str, Set[str]] = {
    "proposed": {"confirmed", "cancelled", "expired"},
    "confirmed": {"running", "cancelled", "expired"},
    "running": {"succeeded", "failed"},
    "succeeded": set(),
    "failed": set(),
    "cancelled": set(),
    "expired": set(),
}


class InvalidActionTransition(ValueError):
    def __init__(self, current: str, target: str) -> None:
        super().__init__(f"cannot transition agent action from {current!r} to {target!r}")
        self.current = current
        self.target = target


def transition_action(current: str, target: str) -> str:
    if current not in ACTION_STATUSES or target not in ACTION_STATUSES:
        raise InvalidActionTransition(current, target)
    allowed = _ALLOWED_TRANSITIONS.get(current, set())
    if target not in allowed:
        raise InvalidActionTransition(current, target)
    return target
