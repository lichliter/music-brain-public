"""Shared identifiers."""

PROVIDERS: tuple[str, ...] = ("spotify", "apple", "ytm")
CONCERT_PROVIDERS = ("jambase", "seatgeek")


PAIR_AUDIT_REASONS = frozenset({"duplicate_recording", "exclusion_recheck"})
AUDIT_REASONS = PAIR_AUDIT_REASONS | {"binding_conflict"}


def is_provider(value: str) -> bool:
    return value in PROVIDERS
