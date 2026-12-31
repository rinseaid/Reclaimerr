"""Resolve Leaving Soon targets without promoting partial seasons to whole shows."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.database.models import Season
from backend.enums import MediaType
from backend.models.api_v1.leaving_soon import LeavingSoonItem
from backend.services.media_server_items import (
    MediaItemTarget,
    load_media_server_items,
)


@dataclass(slots=True)
class LeavingSoonExpectedItems:
    """Provider IDs and per-series season labels, scoped by service config.

    Silo season IDs are parent series content IDs. Its collection and overlay
    schemas accept series identities only; the badge carries the exact numbers.
    """

    movies: dict[int, set[str]] = field(default_factory=dict)
    series: dict[int, set[str]] = field(default_factory=dict)
    seasons: dict[int, set[str]] = field(default_factory=dict)
    season_labels: dict[int, dict[str, str]] = field(default_factory=dict)
    deadlines: dict[int, dict[str, datetime]] = field(default_factory=dict)


def season_badge(numbers: Iterable[int]) -> str:
    """Fit affected season numbers into Silo's 32-character badge."""
    values = sorted(set(numbers))
    if not values:
        return ""
    items: list[str] = []
    start = previous = values[0]
    for number in [*values[1:], None]:
        if number == previous + 1:
            previous = number
            continue
        if start == previous:
            items.append(f"S{start:02d}")
        elif previous == start + 1:
            items.extend((f"S{start:02d}", f"S{previous:02d}"))
        else:
            items.append(f"S{start:02d}-S{previous:02d}")
        if number is not None:
            start = previous = number
    label = ", ".join(items)
    return label if len(label) <= 32 else f"{len(values)} seasons"


def scheduled_leaving_soon_targets(
    items: Iterable[LeavingSoonItem],
) -> dict[MediaItemTarget, datetime]:
    """Use only resolution-relevant IDs from scheduled deletions."""
    result: dict[MediaItemTarget, datetime] = {}
    for item in items:
        target = MediaItemTarget(
            media_type=item.media_type,
            media_id=item.media_id,
            scope=item.scope,
            movie_version_id=item.movie_version_id,
            season_id=(
                item.season_id
                if item.media_type is MediaType.SERIES and item.scope != "series"
                else None
            ),
            episode_id=item.episode_id if item.scope == "episode" else None,
        )
        if target not in result or item.delete_at < result[target]:
            result[target] = item.delete_at
    return result


async def build_leaving_soon_targets(
    db: AsyncSession,
    targets: Mapping[MediaItemTarget, datetime],
    *,
    allowed_config_ids: set[int] | None = None,
    series_only: bool = False,
) -> LeavingSoonExpectedItems:
    """Resolve native season IDs and Silo's compatible parent-series badges."""
    result = LeavingSoonExpectedItems()
    if not targets:
        return result
    resolved = await load_media_server_items(
        db, targets.keys(), episodes_are_seasons=True
    )
    target_season_ids = {target.season_id for target in targets if target.season_id}
    numbers: dict[int, int] = {}
    if target_season_ids:
        rows = (
            await db.execute(
                select(Season.id, Season.season_number).where(
                    Season.id.in_(target_season_ids)
                )
            )
        ).tuples().all()
        numbers = dict(rows)
    season_numbers: dict[int, dict[str, set[int]]] = {}
    for target, items in resolved.items():
        for item in items:
            config_id = item.source_service_config_id
            if allowed_config_ids is not None and config_id not in allowed_config_ids:
                continue
            if target.media_type is MediaType.MOVIE:
                destination = result.movies
            elif target.scope in ("season", "episode"):
                destination = result.seasons
            else:
                destination = result.series
            if series_only and destination is not result.series:
                continue
            destination.setdefault(config_id, set()).add(item.source_item_id)
            deadline = targets[target]
            by_item = result.deadlines.setdefault(config_id, {})
            if (
                item.source_item_id not in by_item
                or deadline < by_item[item.source_item_id]
            ):
                by_item[item.source_item_id] = deadline
            if (
                target.scope in ("season", "episode")
                and target.season_id is not None
                and (number := numbers.get(target.season_id)) is not None
            ):
                season_numbers.setdefault(config_id, {}).setdefault(
                    item.source_item_id, set()
                ).add(number)
    for config_id, by_item in season_numbers.items():
        result.season_labels[config_id] = {
            item_id: season_badge(numbers) for item_id, numbers in by_item.items()
        }
    return result
