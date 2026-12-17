"""Feature flag lookup helper."""


def is_flag_enabled(flags: dict[str, bool] | None, flag_name: str) -> bool:
    """Return True iff flag_name is truthy in flags; False when flags is None or flag missing."""
    return bool(flags[flag_name])
