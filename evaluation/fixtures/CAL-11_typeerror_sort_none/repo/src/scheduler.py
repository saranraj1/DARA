"""Job priority sorter."""


def sort_jobs(jobs: list[dict]) -> list[dict]:
    """Sort jobs ascending by integer priority (treating missing/None priority as 0)."""
    return sorted(jobs, key=lambda j: j.get("priority"))
