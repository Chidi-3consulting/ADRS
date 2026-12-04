"""Expiry-notice stages: how long before a record's deletion date its owner is told.

A schedule is a set of stages in days, e.g. {365, 180, 30}. Each stage is sent once for a
record's current end date. The smallest stage is the review stage: from then on the record is
"due for review" and waits for a disposal decision.
"""

NOTICE_STAGE_CHOICES = {
    365: "1 year",
    180: "6 months",
    90: "3 months",
    30: "1 month",
    14: "2 weeks",
    7: "1 week",
}

DEFAULT_STAGES = [30]


def parse_stages(value, allowed=None) -> list:
    """'30,365, 180' -> [365, 180, 30]. Unknown, blank or garbled parts are dropped.

    With ``allowed`` (an iterable of ints) only those stages are kept; without it any
    whole number from 1 to 3650 days is accepted (older single-number settings)."""
    out = set()
    for part in str(value or "").replace(";", ",").split(","):
        part = part.strip()
        if not part.isdigit():
            continue
        days = int(part)
        if allowed is not None and days not in allowed:
            continue
        if 1 <= days <= 3650:
            out.add(days)
    return sorted(out, reverse=True)


def format_stages(stages) -> str:
    return ",".join(str(s) for s in sorted(set(stages), reverse=True))


def stage_label(days: int) -> str:
    return NOTICE_STAGE_CHOICES.get(days, f"{days} days")
