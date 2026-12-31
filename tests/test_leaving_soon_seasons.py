from __future__ import annotations

import unittest
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from backend.api.routes.settings.general import (
    _cleanup_leaving_soon_collections_on_disable,
)
from backend.database import Base
from backend.database.models import (
    BackgroundJob,
    Episode,
    GeneralSettings,
    ReclaimCandidate,
    ScheduledDeletion,
    Season,
    Series,
    SeriesServiceRef,
    ServiceConfig,
    SupplementalMediaMatch,
)
from backend.enums import (
    BackgroundJobType,
    LeavingSoonCollectionMembership,
    MediaType,
    Service,
)
from backend.models.settings import GeneralSettingsResponse
from backend.services.leaving_soon_targets import season_badge
from backend.services.plex import PlexService
from backend.tasks import cleanup


def test_season_badge_formatting() -> None:
    assert season_badge([]) == ""
    assert season_badge([1]) == "S01"
    assert season_badge([1, 2]) == "S01, S02"
    assert season_badge([1, 2, 3, 4]) == "S01-S04"
    assert season_badge([3, 1, 2, 1]) == "S01-S03"
    assert season_badge([1, 2, 4, 5, 6, 8]) == "S01, S02, S04-S06, S08"
    assert season_badge([1, 3, 5, 7, 9, 11, 13, 15, 17]) == "9 seasons"


def test_settings_reject_colliding_season_collection_title() -> None:
    with pytest.raises(ValidationError, match="must be different"):
        GeneralSettingsResponse(
            leaving_soon_movie_collection_title="Leaving Soon [Movies]",
            leaving_soon_series_collection_title="Leaving Soon [Series]",
            leaving_soon_seasons_collection_title="leaving soon [series]",
        )


class LeavingSoonSeasonsResolutionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        async with self.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        self.sessionmaker = async_sessionmaker(self.engine, expire_on_commit=False)

    async def asyncTearDown(self) -> None:
        await self.engine.dispose()

    async def test_season_and_episode_candidates_stay_out_of_series_collection(
        self,
    ) -> None:
        async with self.sessionmaker() as db:
            db.add(
                GeneralSettings(
                    leaving_soon_enabled=True,
                    auto_delete_series_delay_days=7,
                )
            )
            plex = ServiceConfig(
                service_type=Service.PLEX,
                name="Plex",
                base_url="http://plex",
                api_key="key",
                enabled=True,
                is_main=True,
            )
            silo = ServiceConfig(
                service_type=Service.SILO,
                name="Silo",
                base_url="http://silo",
                api_key="key",
                enabled=True,
            )
            db.add_all([plex, silo])
            partial_show = Series(title="Partial Show", tmdb_id=101)
            full_show = Series(title="Full Show", tmdb_id=102)
            db.add_all([partial_show, full_show])
            await db.flush()

            plex_id = plex.id
            silo_id = silo.id

            db.add_all(
                [
                    SeriesServiceRef(
                        series_id=partial_show.id,
                        service=Service.PLEX,
                        service_id="plex-partial-show",
                        library_id="tv",
                        library_name="TV",
                    ),
                    SeriesServiceRef(
                        series_id=full_show.id,
                        service=Service.PLEX,
                        service_id="plex-full-show",
                        library_id="tv",
                        library_name="TV",
                    ),
                    SupplementalMediaMatch(
                        media_type=MediaType.SERIES,
                        series_id=partial_show.id,
                        source_service=Service.SILO,
                        source_service_config_id=silo.id,
                        source_item_id="silo-partial-show",
                    ),
                    SupplementalMediaMatch(
                        media_type=MediaType.SERIES,
                        series_id=full_show.id,
                        source_service=Service.SILO,
                        source_service_config_id=silo.id,
                        source_item_id="silo-full-show",
                    ),
                ]
            )

            s1 = Season(
                series_id=partial_show.id,
                season_number=1,
                plex_season_rating_key="plex-s1",
            )
            s2 = Season(
                series_id=partial_show.id,
                season_number=2,
                plex_season_rating_key="plex-s2",
            )
            db.add_all([s1, s2])
            await db.flush()

            ep = Episode(
                season_id=s2.id,
                episode_number=3,
                plex_rating_key="plex-s2-e3",
            )
            db.add(ep)
            await db.flush()

            c_season = ReclaimCandidate(
                media_type=MediaType.SERIES,
                series_id=partial_show.id,
                season_id=s1.id,
                matched_rule_ids=[],
                matched_criteria={},
                reason="season",
            )
            c_episode = ReclaimCandidate(
                media_type=MediaType.SERIES,
                series_id=partial_show.id,
                season_id=s2.id,
                episode_id=ep.id,
                matched_rule_ids=[],
                matched_criteria={},
                reason="episode",
            )
            c_full = ReclaimCandidate(
                media_type=MediaType.SERIES,
                series_id=full_show.id,
                matched_rule_ids=[],
                matched_criteria={},
                reason="series",
            )
            db.add_all([c_season, c_episode, c_full])
            await db.flush()
            c_season.auto_delete_timer_started_at = datetime(2026, 9, 10)
            c_episode.auto_delete_timer_started_at = datetime(2026, 9, 2)
            c_full.auto_delete_timer_started_at = datetime(2026, 9, 5)
            await db.commit()

        async with self.sessionmaker() as db:
            configs = await cleanup._get_enabled_leaving_soon_configs(db)
            expected = await cleanup._build_leaving_soon_expected_item_ids(db, configs)

        self.assertEqual(expected.series, {plex_id: {"plex-full-show"}, silo_id: {"silo-full-show"}})
        self.assertEqual(
            expected.seasons,
            {plex_id: {"plex-s1", "plex-s2"}, silo_id: {"silo-partial-show"}},
        )
        self.assertEqual(
            expected.season_labels,
            {
                plex_id: {"plex-s1": "S01", "plex-s2": "S02"},
                silo_id: {"silo-partial-show": "S01, S02"},
            },
        )
        # Earliest deadline wins on Silo's shared parent show card (2026-09-02 + 7d).
        self.assertEqual(
            expected.deadlines[silo_id]["silo-partial-show"],
            datetime(2026, 9, 9, tzinfo=UTC),
        )
        self.assertEqual(
            expected.deadlines[plex_id]["plex-s1"],
            datetime(2026, 9, 17, tzinfo=UTC),
        )
        self.assertEqual(
            expected.deadlines[plex_id]["plex-s2"],
            datetime(2026, 9, 9, tzinfo=UTC),
        )

    async def test_scheduled_only_keeps_season_schedule_in_seasons_bucket(self) -> None:
        async with self.sessionmaker() as db:
            db.add(
                GeneralSettings(
                    leaving_soon_enabled=True,
                    leaving_soon_collection_membership=(
                        LeavingSoonCollectionMembership.SCHEDULED_ONLY.value
                    ),
                )
            )
            plex = ServiceConfig(
                service_type=Service.PLEX,
                name="Plex",
                base_url="http://plex",
                api_key="key",
                enabled=True,
                is_main=True,
            )
            series = Series(title="Scheduled Show", tmdb_id=202)
            db.add_all([plex, series])
            await db.flush()
            plex_id = plex.id
            db.add(
                SeriesServiceRef(
                    series_id=series.id,
                    service=Service.PLEX,
                    service_id="plex-scheduled-show",
                    library_id="tv",
                    library_name="TV",
                )
            )
            season = Season(
                series_id=series.id,
                season_number=4,
                plex_season_rating_key="plex-s4",
            )
            db.add(season)
            await db.flush()
            when = datetime(2027, 1, 15, 0, 0)
            job = BackgroundJob(
                job_type=BackgroundJobType.CANDIDATE_FILE_OP,
                scheduled_at=when,
            )
            db.add(job)
            await db.flush()
            db.add(
                ScheduledDeletion(
                    scheduled_at=when,
                    job_id=job.id,
                    target={
                        "media_type": "series",
                        "media_id": series.id,
                        "scope": "season",
                        "season_id": season.id,
                        "title": "Scheduled Show",
                        "operation": "delete",
                    },
                    created_by_username="admin",
                    state="scheduled",
                )
            )
            await db.commit()

        async with self.sessionmaker() as db:
            configs = await cleanup._get_enabled_leaving_soon_configs(db)
            expected = await cleanup._build_leaving_soon_expected_item_ids(
                db,
                configs,
                membership=LeavingSoonCollectionMembership.SCHEDULED_ONLY.value,
            )

        self.assertEqual(expected.series, {})
        self.assertEqual(expected.seasons, {plex_id: {"plex-s4"}})
        self.assertEqual(expected.season_labels, {plex_id: {"plex-s4": "S04"}})

    async def test_prune_season_candidate_targets_season_collection_only(self) -> None:
        async with self.sessionmaker() as db:
            db.add(GeneralSettings(leaving_soon_enabled=True))
            plex = ServiceConfig(
                service_type=Service.PLEX,
                name="Plex",
                base_url="http://plex",
                api_key="key",
                enabled=True,
                is_main=True,
            )
            series = Series(title="Prune Show", tmdb_id=303)
            db.add_all([plex, series])
            await db.flush()
            plex_id = plex.id
            season = Season(
                series_id=series.id,
                season_number=2,
                plex_season_rating_key="plex-s2",
            )
            db.add(season)
            await db.flush()
            candidate = ReclaimCandidate(
                media_type=MediaType.SERIES,
                series_id=series.id,
                season_id=season.id,
                matched_rule_ids=[],
                matched_criteria={},
                reason="season prune",
            )
            db.add(candidate)
            await db.commit()
            candidate_id = candidate.id

        fake_plex = AsyncMock()
        with (
            patch.object(cleanup, "async_db", self.sessionmaker),
            patch.object(
                cleanup.service_manager, "get_media_server", return_value=fake_plex
            ),
        ):
            await cleanup._prune_leaving_soon_before_candidate_actions([candidate_id])

        fake_plex.prune_leaving_soon_items.assert_awaited_once()
        kwargs = fake_plex.prune_leaving_soon_items.await_args.kwargs
        self.assertEqual(kwargs["movie_item_ids"], set())
        self.assertEqual(kwargs["series_item_ids"], set())
        self.assertEqual(kwargs["season_item_ids"], {"plex-s2"})
        self.assertEqual(kwargs["seasons_title"], "Leaving Soon [Seasons]")

    async def test_disable_leaving_soon_deletes_season_collection_too(self) -> None:
        async with self.sessionmaker() as db:
            plex = ServiceConfig(
                service_type=Service.PLEX,
                name="Plex",
                base_url="http://plex",
                api_key="key",
                enabled=True,
                is_main=True,
            )
            db.add(plex)
            await db.flush()
            settings = GeneralSettings(
                leaving_soon_enabled=False,
                leaving_soon_last_success_titles={
                    str(plex.id): {
                        "movies": "Leaving Soon [Movies]",
                        "series": "Leaving Soon [Series]",
                        "seasons": "Leaving Soon [Seasons]",
                    }
                },
            )
            db.add(settings)
            await db.commit()

            fake_plex = AsyncMock()
            with patch(
                "backend.api.routes.settings.general.service_manager.get_media_server",
                return_value=fake_plex,
            ):
                await _cleanup_leaving_soon_collections_on_disable(db, settings)

            fake_plex.delete_leaving_soon_collections.assert_awaited_once_with(
                movie_title="Leaving Soon [Movies]",
                series_title="Leaving Soon [Series]",
                seasons_title="Leaving Soon [Seasons]",
            )


class PlexSeasonCollectionTests(unittest.IsolatedAsyncioTestCase):
    async def test_plex_season_sections_resolve_show_libraries_and_type_3(self) -> None:
        class FakePlex(PlexService):
            def __init__(self) -> None:
                self.plex_url = "http://plex"
                self.plex_token = "tok"
                self.calls: list[dict[str, Any]] = []

                class Resp:
                    def raise_for_status(self) -> None:
                        return None

                    def json(self) -> dict[str, Any]:
                        return {"MediaContainer": {"Metadata": [{"ratingKey": "999"}]}}

                class FakeSession:
                    def __init__(self, calls: list[dict[str, Any]]) -> None:
                        self._calls = calls

                    async def post(
                        self, url: str, params: dict[str, Any] | None = None, **_: Any
                    ) -> Resp:
                        self._calls.append(dict(params or {}))
                        return Resp()

                self.session = FakeSession(self.calls)  # type: ignore[assignment]

            async def get_library_sections(self) -> list[dict[str, Any]]:
                return [
                    {"key": "1", "type": "movie"},
                    {"key": "2", "type": "show"},
                ]

            async def _get_collection_item_uri_prefix(self) -> str:
                return "server://abc/com.plexapp.plugins.library/library/metadata/"

            async def _get_collection_child_ids_ordered(
                self, collection_id: str, **_: Any
            ) -> list[str]:
                return ["s1"]

        fake = FakePlex()
        section_ids = await fake._get_section_ids_by_type("season")
        self.assertEqual(section_ids, ["2"])
        created_key = await fake._create_collection(
            section_id="2",
            section_type="season",
            collection_title="Leaving Soon [Seasons]",
            item_ids=["s1"],
            existing_collection_ids=set(),
        )
        self.assertEqual(created_key, "999")
        self.assertEqual(fake.calls[0]["type"], "3")

    async def test_plex_replace_collection_deletes_old_before_creating_new(self) -> None:
        events: list[str] = []

        class FakePlex(PlexService):
            def __init__(self) -> None:
                pass

            async def _delete_collection(
                self, *, section_id: str, collection_id: str
            ) -> None:
                events.append(f"delete:{collection_id}")

            async def _create_collection(self, **kwargs: Any) -> str:
                events.append(f"create:{kwargs['collection_title']}")
                return "new-1"

            async def _apply_collection_poster(self, **kwargs: Any) -> str | None:
                return kwargs["collection_id"]

            async def _apply_collection_sort(self, **kwargs: Any) -> str | None:
                return kwargs["collection_id"]

            async def _apply_collection_visibility(self, **kwargs: Any) -> None:
                return None

        fake = FakePlex()
        from backend.enums import LeavingSoonCollectionSort
        from backend.utils.helpers import LeavingSoonVisibility

        result = await fake._replace_collection(
            section_id="2",
            section_type="season",
            collection_title="Leaving Soon [Seasons]",
            existing_collection_ids=["old-1"],
            replaced_collection_ids=["old-1"],
            ordered_item_ids=["s1"],
            collection_sort=LeavingSoonCollectionSort.DEFAULT,
            poster=None,
            visibility=LeavingSoonVisibility(),
        )
        self.assertEqual(result, "new-1")
        self.assertEqual(events, ["delete:old-1", "create:Leaving Soon [Seasons]"])
