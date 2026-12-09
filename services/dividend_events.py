"""Reconcile official distribution observations without guessing conflicts."""

from collections import defaultdict
from collections.abc import Iterable, Iterator
from datetime import date

from domain import DividendEvent, Market

FIELDS = (
    "record_date",
    "payment_date",
    "cash_dividend_per_share",
    "stock_dividend_per_share",
)


def distribution_key(item: DividendEvent) -> tuple[Market, str, date]:
    return item.market, item.symbol, item.ex_dividend_date


def compatible(left: DividendEvent, right: DividendEvent) -> bool:
    return distribution_key(left) == distribution_key(right) and all(
        a is None or b is None or a == b
        for a, b in ((getattr(left, field), getattr(right, field)) for field in FIELDS)
    )


def merge_distribution(known: DividendEvent, incoming: DividendEvent) -> DividendEvent:
    return known.model_copy(
        update={
            **{
                field: getattr(incoming, field)
                for field in FIELDS
                if getattr(known, field) is None
            },
            "source": " + ".join(
                sorted(set(known.source.split(" + ") + incoming.source.split(" + ")))
            ),
            "fetched_at": max(known.fetched_at, incoming.fetched_at),
        }
    )


def reconcile_distributions(events: Iterable[DividendEvent]) -> list[DividendEvent]:
    groups = defaultdict(list)
    for item in events:
        groups[distribution_key(item)].append(item)
    output = []
    for group in groups.values():
        remaining = sorted(
            group,
            key=lambda item: (
                -sum(getattr(item, field) is not None for field in FIELDS),
                item.source_event_id,
            ),
        )
        while remaining:
            item = remaining.pop(0)
            for other in tuple(remaining):
                # A partial row may describe several different distributions.
                # Retain it separately if it cannot identify just one.
                alternatives = (
                    candidate
                    for candidate in remaining
                    if candidate is not other and compatible(candidate, other)
                )
                if compatible(item, other) and all(
                    compatible(item, alternative) for alternative in alternatives
                ):
                    item = merge_distribution(item, other)
                    remaining.remove(other)
            output.append(item)
    return sorted(
        output,
        key=lambda item: (
            item.ex_dividend_date,
            item.symbol,
            item.market.value,
            item.source_event_id,
        ),
    )


def recognizable_distributions(
    events: Iterable[DividendEvent],
) -> Iterator[DividendEvent]:
    """Exclude competing cash observations unless their dates distinguish them."""
    groups = defaultdict(list)
    for item in reconcile_distributions(events):
        if item.cash_dividend_per_share is not None and item.payment_date is not None:
            groups[distribution_key(item)].append(item)
    for group in groups.values():
        for item in group:
            if any(
                other is not item
                and item.payment_date == other.payment_date
                and (
                    item.record_date is None
                    or other.record_date is None
                    or item.record_date == other.record_date
                )
                for other in group
            ):
                continue
            yield item
