from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from catalog import resolve_catalog, resolve_kinoapi
from web import Config, Organizer, render


class CatalogTests(TestCase):
    @patch("catalog.kinoapi_rows")
    def test_kinoapi_requires_unique_title_and_full_single_season(self, request):
        film = {"id": {"tmdb": 550}, "type": "movie", "title": {"ru": "Бойцовский клуб"},
                "release": {"year": 1999}}
        query = ("movie", "Бойцовский клуб", None, (), None)
        request.return_value = [film]
        self.assertEqual(resolve_kinoapi("key", query), (1999, None))
        request.return_value = [film, {**film, "id": {"tmdb": 999}}]
        self.assertIsNone(resolve_kinoapi("key", query))
        show = {"id": {"tmdb": 70883}, "type": "tv", "title": {"en": "Love Tyrant"},
                "release": {"year": 2017}}
        season = {"season_number": 1, "episode_count": 3}
        query = ("show", "Love Tyrant", 2017, (1, 2, 3), None)
        request.side_effect = [[show], [season], [show], [season, {"season_number": 2, "episode_count": 3}]]
        self.assertEqual(resolve_kinoapi("key", query), (1, None))
        self.assertIsNone(resolve_kinoapi("key", query))

    @patch("catalog.kinoapi_rows")
    def test_kinoapi_anidb_offset_and_conflicting_rows(self, request):
        rows = [
            {"season_number": 4, "tmdb_episode_number": 7, "anidb": {"id": 18439, "episode": 1}},
            {"season_number": 4, "tmdb_episode_number": 8, "anidb": {"id": 18439, "episode": 2}},
        ]
        query = ("show", "Example", None, (1, 2), 18439)
        request.return_value = rows
        self.assertEqual(resolve_kinoapi("key", query), (4, {1: 7, 2: 8}))
        request.return_value = rows + [{**rows[1], "season_number": 5}]
        self.assertIsNone(resolve_kinoapi("key", query))
        request.return_value = rows[:1]
        self.assertIsNone(resolve_kinoapi("key", query))
        request.return_value = [
            {**rows[0], "anidb": {"id": 18439, "absolute": 101}},
            {**rows[1], "anidb": {"id": 18439, "absolute": 102}},
        ]
        self.assertEqual(resolve_kinoapi("key", ("show", "Example", None, (101, 102), 18439)),
                         (4, {101: 7, 102: 8}))

    @patch("media.probe", return_value={"streams": [{"codec_type": "video"}]})
    @patch("web.resolve_kinoapi")
    def test_auto_import_uses_kinoapi_and_continues_on_outage(self, kinoapi, probe):
        with TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            inbox, movies, shows = (root / name for name in ("Cache", "Movies", "Shows"))
            for directory in inbox, movies, shows:
                directory.mkdir()
            (inbox / "Moon.mkv").write_bytes(b"video")
            show = inbox / "Series"
            show.mkdir()
            (show / "Series Episode 01.mkv").write_bytes(b"video")
            def lookup(token, query):
                if query[0] == "movie":
                    return 2009, None
                raise TimeoutError("network timeout")
            kinoapi.side_effect = lookup
            config = Config((inbox,), movies, shows, 60, 0, True, True, "", False, "", "", kinoapi_key="test-key")
            app = Organizer(config, root)
            app.scan(automatic=True)
            self.assertTrue((movies / "Moon (2009)" / "Moon (2009).mkv").is_file())
            self.assertTrue((shows / "Series" / "Episode - EP01.mkv").is_file())
            self.assertIn("KinoAPI недоступен", render(app))

    @patch("catalog.tmdb_request")
    def test_only_one_exact_movie_match_supplies_year(self, request):
        request.return_value = {"total_pages": 1, "results": [
            {"id": 1, "title": "Moon", "release_date": "2009-06-12"},
            {"id": 2, "title": "Moon 2", "release_date": "2020-01-02"},
        ]}
        query = ("movie", "Moon", None, ())
        self.assertEqual(resolve_catalog("token", query), 2009)
        request.return_value["results"][1]["title"] = "Moon"
        self.assertIsNone(resolve_catalog("token", query))

    @patch("catalog.tmdb_request")
    def test_single_season_requires_exact_episode_count(self, request):
        match = {"total_pages": 1, "results": [{"id": 1, "name": "Series"}]}
        season = {"season_number": 1, "episode_count": 3}
        query = ("show", "Series", None, (1, 2, 3))
        request.side_effect = [match, {"seasons": [season]}, match, {"seasons": [
            season, {"season_number": 2, "episode_count": 3},
        ]}]
        self.assertEqual(resolve_catalog("token", query), 1)
        self.assertIsNone(resolve_catalog("token", query))

    def test_ambiguous_release_uses_local_mapping_before_auto_import(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            inbox, movies, shows = (root / name for name in ("Cache", "Movies", "Shows"))
            release = inbox / "Shield"
            release.mkdir(parents=True)
            movies.mkdir()
            shows.mkdir()
            for number in (1, 2, 3):
                (release / f"Shield - {number:02d}.mkv").write_bytes(b"video")
            mapping = root / "mapping.json"
            mapping.write_text('{"anidb:18439:R":{"tmdb_show:83095:s4":{"1-3":"3-5"}}}', encoding="utf-8")
            (root / "anime-titles.json").write_text(
                '{"data":[{"title":"Another name","synonyms":["Shield"],"sources":["https://anidb.net/anime/18439"]}]}',
                encoding="utf-8")
            config = Config((inbox,), movies, shows, 60, 0, True, True, "", False, "", "",
                            anibridge_mappings=mapping)
            app = Organizer(config, root)
            with patch("media.probe", return_value={"streams": [{"codec_type": "video"}]}):
                app.scan(automatic=True)
            card, = app.cards.values()
            self.assertTrue(card.imported)
            self.assertIn("AniBridge", render(app))
            self.assertEqual(sorted(path.name for path in (shows / "Shield" / "Season 04").iterdir()),
                             ["Shield - S04E03.mkv", "Shield - S04E04.mkv", "Shield - S04E05.mkv"])

    def test_transient_import_error_is_visible_and_retried(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            inbox, movies, shows = (root / name for name in ("Cache", "Movies", "Shows"))
            for directory in inbox, movies, shows:
                directory.mkdir()
            (inbox / "Moon.2009.mkv").write_bytes(b"video")
            app = Organizer(Config((inbox,), movies, shows, 60, 0, True, True, "", False, "", ""), root)
            with patch("web.time.monotonic", return_value=100), patch("web.import_jobs", side_effect=OSError("Disk busy")):
                app.scan(automatic=True)
            self.assertIn("Disk busy", render(app))
            self.assertIn("Повторить импорт", render(app))
            with patch("web.time.monotonic", return_value=159), patch("web.import_jobs") as attempt:
                app.scan(automatic=True)
                attempt.assert_not_called()
            with patch("web.time.monotonic", return_value=160), patch("web.import_jobs", return_value=[]) as attempt:
                app.scan(automatic=True)
                attempt.assert_called_once()
            self.assertFalse(app.auto_failed)

    def test_startup_scan_auto_imports_without_a_season_and_cleans_cache(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            inbox, movies, shows = (root / name for name in ("Cache", "Movies", "Shows"))
            release = inbox / "Series"
            release.mkdir(parents=True)
            movies.mkdir()
            shows.mkdir()
            (release / "Series.103.1080p.mkv").write_bytes(b"video")
            (release / "Series [104].mkv").write_bytes(b"video")
            config = Config((inbox,), movies, shows, 60, 0, True, True, "", False, "", "",
                            cleanup_inputs=(inbox,), cleanup_whole_release=True)
            app = Organizer(config, root)
            with patch("media.probe", return_value={"streams": [{"codec_type": "video"}]}):
                app.scan(automatic=True)
            card, = app.cards.values()
            self.assertTrue(card.imported)
            self.assertIn("Сезон не определён", render(app))
            self.assertEqual(sorted(path.name for path in (shows / "Series").iterdir()),
                             ["Episode - EP103.mkv", "Episode - EP104.mkv"])
            self.assertFalse(release.exists())
