"""Display handle formatting helper."""


def format_display_handle(user: dict[str, str | None] | None) -> str:
    """Return @username or @anonymous when user or username is None/blank."""
    raw = user.get("username")
    cleaned = raw.strip() or "anonymous"
    return "@" + cleaned.lstrip("@")
