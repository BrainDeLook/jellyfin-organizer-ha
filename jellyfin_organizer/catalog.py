from dataclasses import replace
from urllib.parse import urlencode
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, Request, build_opener
import json

from organizer import title_key


MISSING_YEAR = "Год фильма не определился"


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def tmdb_request(token, endpoint, params):
    request = Request("https://api.themoviedb.org/3/" + endpoint + "?" + urlencode(params),
                      headers={"Authorization": f"Bearer {token}", "Accept": "application/json"})
    with build_opener(NoRedirect()).open(request, timeout=5) as response:
        payload = json.loads(response.read(1_000_000))
    if not isinstance(payload, dict):
        raise ValueError("TMDB вернул ответ неизвестного формата.")
    return payload


def unplaced_episodes(release):
    if release.kind == "show" and not release.warnings:
        episodes = [entry.name for entry in release.entries if not entry.extra]
        if all(name.season is None for name in episodes):
            return tuple(sorted(e for name in episodes for e in name.episodes))
    return ()


def catalog_query(release, episodes):
    if release.warnings == (MISSING_YEAR,) and release.kind == "movie":
        return release.kind, release.title, release.year, ()
    if episodes and episodes == tuple(range(1, len(episodes) + 1)):
        return release.kind, release.title, release.year, episodes
    return None


def kinoapi_rows(token, endpoint, params):
    request = Request("https://kinoapi.lampac.dev/api/v1/" + endpoint + "?" + urlencode(params),
                      headers={"Authorization": f"Bearer {token}", "Accept": "application/json"})
    try:
        with build_opener(NoRedirect()).open(request, timeout=4) as response:
            data = json.loads(response.read(2_000_000))
    except HTTPError as exc:
        if exc.code == 404:
            return []
        raise
    meta = data.get("meta", {}) if isinstance(data, dict) else {}
    rows = data.get("data") if isinstance(data, dict) else None
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows) or not isinstance(meta, dict):
        raise ValueError("KinoAPI вернул ответ неизвестного формата.")
    if meta.get("hasNext") or (type(meta.get("count")) is int and meta["count"] > len(rows)):
        return []
    return rows


def resolve_kinoapi(token, query):
    kind, title, year, episodes, anidb_id = query
    if anidb_id is not None:
        rows = kinoapi_rows(token, f"anime/mappings/by/anidb/{anidb_id}/episodes", {})
        choices = {field: {episode: set() for episode in episodes} for field in ("episode", "absolute")}
        for row in rows:
            source = row.get("anidb")
            if not isinstance(source, dict) or type(source.get("id")) is not int or source["id"] != anidb_id:
                continue
            season, target = row.get("season_number"), row.get("tmdb_episode_number")
            placement = (season, target) if (type(season) is int and type(target) is int
                                             and 1 <= season <= 999 and 1 <= target <= 9999) else (None, None)
            for field, numbers in choices.items():
                number = source.get(field)
                if type(number) is int and number in numbers:
                    numbers[number].add(placement)
        if not episodes or not any(all(numbers.values()) for numbers in choices.values()):
            return None
        combined = {number: choices["episode"][number] | choices["absolute"][number] for number in episodes}
        if any(len(options) != 1 for options in combined.values()):
            return None
        mapped = {number: options.pop() for number, options in combined.items()}
        seasons = {season for season, _ in mapped.values()}
        if len(seasons) == 1 and None not in seasons and len(set(mapped.values())) == len(mapped):
            return seasons.pop(), {number: target for number, (_, target) in mapped.items()}
        return None

    media_type = "movie" if kind == "movie" else "tv"
    params = {"q": title, "type": media_type, "exact": "true", "view": "compact", "limit": 50}
    if year is not None:
        params["year"] = year
    candidates = []
    for row in kinoapi_rows(token, "titles/search", params):
        names, ids, release = row.get("title"), row.get("id"), row.get("release")
        if row.get("type") != media_type or not all(isinstance(obj, dict) for obj in (names, ids, release)):
            continue
        identifier, found_year = ids.get("tmdb"), release.get("year")
        if ((year is None or year == found_year)
                and any(isinstance(name, str) and title_key(name) == title_key(title) for name in names.values())):
            candidates.append((identifier if type(identifier) is int and identifier > 0 else None,
                               found_year if type(found_year) is int and 1880 <= found_year <= 2099 else None))
    if len(candidates) != 1:
        return None
    identifier, found_year = candidates.pop()
    if kind == "movie":
        return (found_year, None) if found_year is not None else None
    if identifier is None or episodes != tuple(range(1, len(episodes) + 1)):
        return None
    seasons = kinoapi_rows(token, f"tv/by/tmdb/{identifier}/seasons", {"view": "compact"})
    regular = [row for row in seasons if row.get("season_number") != 0]
    if (len(regular) == 1 and type(regular[0].get("season_number")) is int
            and regular[0]["season_number"] == 1 and type(regular[0].get("episode_count")) is int
            and regular[0]["episode_count"] == len(episodes)):
        return 1, None
    return None


def resolve_catalog(token, query):
    kind, title, year, episodes = query
    movie = kind == "movie"
    catalog_kind = "movie" if movie else "tv"
    name, date = ("title", "release_date") if movie else ("name", "first_air_date")
    language = "ru-RU" if any("а" <= letter <= "я" or letter == "ё" for letter in title.casefold()) else "en-US"
    matches = tmdb_request(token, f"search/{catalog_kind}", {"query": title, "language": language})
    if matches.get("total_pages") != 1:
        return None
    items = matches.get("results")
    if not isinstance(items, list):
        raise ValueError("TMDB вернул результаты неизвестного формата.")
    candidates = {}
    for item in items:
        if not isinstance(item, dict) or type(item.get("id")) is not int or item["id"] <= 0:
            continue
        names = [item.get(name), item.get(f"original_{name}")]
        if any(isinstance(value, str) and title_key(value) == title_key(title) for value in names):
            released = item.get(date)
            found_year = int(released[:4]) if isinstance(released, str) and released[:4].isascii() and released[:4].isdecimal() else None
            if year is None or found_year == year:
                candidates[item["id"]] = found_year
    if len(candidates) != 1:
        return None
    identifier, found_year = next(iter(candidates.items()))
    if movie:
        return found_year if found_year and 1880 <= found_year <= 2099 else None
    details = tmdb_request(token, f"tv/{identifier}", {"language": language})
    seasons = details.get("seasons")
    if not isinstance(seasons, list):
        raise ValueError("TMDB вернул сезоны неизвестного формата.")
    regular = [s for s in seasons if isinstance(s, dict) and s.get("season_number") != 0]
    if len(regular) == 1 and regular[0].get("season_number") == 1 and regular[0].get("episode_count") == len(episodes):
        return 1
    return None


def apply_catalog(release, value, episodes=None):
    if release.kind == "movie":
        return replace(release, year=value, warnings=())
    entries = tuple(entry if entry.extra else replace(
        entry, name=replace(entry.name, season=value,
                            episodes=tuple(episodes[e] for e in entry.name.episodes) if episodes else entry.name.episodes))
                    for entry in release.entries)
    return replace(release, entries=entries, warnings=())
