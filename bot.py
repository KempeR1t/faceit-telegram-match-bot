#!/usr/bin/env python3
"""Send Telegram notifications about completed FACEIT matches.

The program performs one polling cycle and exits. In production it is intended
to be started periodically by cron.
"""

from __future__ import annotations

import argparse
import fcntl
import html
import json
import logging
import math
import os
import re
import sys
import tempfile
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import quote, urlsplit
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import requests
from curl_cffi import CurlOpt, requests as curl_requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry


VERSION = "1.10.0"
BASE_DIR = Path(__file__).resolve().parent
FACEIT_API_BASE = "https://open.faceit.com/data/v4"
FACEIT_WEB_BASE = "https://www.faceit.com"
FACEIT_STATS_API_BASE = "https://api.faceit.com"
TELEGRAM_API_BASE = "https://api.telegram.org"
RATING_CHECK_INTERVAL_SECONDS = 10 * 60
RATING_WAITING = "⏳ Rating и Swing ожидаются"
RATING_UPDATE_WINDOW_SECONDS = 4 * 60 * 60
PENDING_MESSAGES_KEY = "__pending_messages__"
SENT_MATCHES_KEY = "__sent_matches__"
LOGGER = logging.getLogger("faceit_match_bot")


class ConfigurationError(ValueError):
    """Raised when an environment variable is missing or invalid."""


class StateError(RuntimeError):
    """Raised when the local state cannot be safely read or written."""


@dataclass(frozen=True)
class Config:
    faceit_api_key: str
    telegram_bot_token: str
    telegram_chat_id: str
    telegram_proxy_url: str | None
    players: dict[str, str]
    game_id: str
    timezone: ZoneInfo
    timezone_name: str
    state_file: Path
    request_timeout: float
    flaresolverr_enabled: bool
    flaresolverr_url: str
    flaresolverr_max_timeout_ms: int
    notify_on_first_run: bool
    log_level: str
    curl_cffi_enabled: bool = True

    @classmethod
    def from_env(cls) -> "Config":
        faceit_api_key = required_env("FACEIT_API_KEY")
        telegram_bot_token = required_env("TELEGRAM_BOT_TOKEN")
        telegram_chat_id = required_env("TELEGRAM_CHAT_ID")
        telegram_proxy_url = normalize_telegram_proxy_url(
            os.getenv("TELEGRAM_PROXY_URL", "")
        )

        raw_players_file = os.getenv("FACEIT_PLAYERS_FILE", "players.json").strip()
        if not raw_players_file:
            raise ConfigurationError("FACEIT_PLAYERS_FILE must not be empty.")
        players_file = Path(raw_players_file).expanduser()
        if not players_file.is_absolute():
            players_file = BASE_DIR / players_file
        players = load_players_file(players_file)

        game_id = os.getenv("FACEIT_GAME", "cs2").strip()
        if not re.fullmatch(r"[A-Za-z0-9_-]+", game_id):
            raise ConfigurationError(
                "FACEIT_GAME may contain only letters, digits, '_' and '-'."
            )

        timezone_name = os.getenv("APP_TIMEZONE", "Europe/Moscow").strip()
        try:
            app_timezone = ZoneInfo(timezone_name)
        except ZoneInfoNotFoundError as exc:
            raise ConfigurationError(
                f"Unknown APP_TIMEZONE: {timezone_name!r}."
            ) from exc

        raw_state_file = os.getenv("STATE_FILE", "last_matches.json").strip()
        if not raw_state_file:
            raise ConfigurationError("STATE_FILE must not be empty.")
        state_file = Path(raw_state_file).expanduser()
        if not state_file.is_absolute():
            state_file = BASE_DIR / state_file

        request_timeout = parse_float_env(
            "REQUEST_TIMEOUT_SECONDS", default=15.0, minimum=1.0, maximum=120.0
        )
        flaresolverr_enabled = parse_bool_env(
            "FLARESOLVERR_ENABLED", default=False
        )
        curl_cffi_enabled = parse_bool_env("CURL_CFFI_ENABLED", default=True)
        flaresolverr_url = normalize_flaresolverr_url(
            os.getenv("FLARESOLVERR_URL", "http://127.0.0.1:8191/v1")
        )
        flaresolverr_max_timeout_ms = parse_int_env(
            "FLARESOLVERR_MAX_TIMEOUT_MS",
            default=120000,
            minimum=1000,
            maximum=300000,
        )
        notify_on_first_run = parse_bool_env("NOTIFY_ON_FIRST_RUN", default=False)

        log_level = os.getenv("LOG_LEVEL", "INFO").strip().upper()
        if log_level not in {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}:
            raise ConfigurationError(
                "LOG_LEVEL must be DEBUG, INFO, WARNING, ERROR or CRITICAL."
            )

        return cls(
            faceit_api_key=faceit_api_key,
            telegram_bot_token=telegram_bot_token,
            telegram_chat_id=telegram_chat_id,
            telegram_proxy_url=telegram_proxy_url,
            players=players,
            game_id=game_id,
            timezone=app_timezone,
            timezone_name=timezone_name,
            state_file=state_file,
            request_timeout=request_timeout,
            flaresolverr_enabled=flaresolverr_enabled,
            flaresolverr_url=flaresolverr_url,
            flaresolverr_max_timeout_ms=flaresolverr_max_timeout_ms,
            notify_on_first_run=notify_on_first_run,
            log_level=log_level,
            curl_cffi_enabled=curl_cffi_enabled,
        )


@dataclass(frozen=True)
class LatestMatchResult:
    ok: bool
    match_id: str | None


@dataclass(frozen=True)
class MatchHistoryResult:
    ok: bool
    # Oldest first, so a failed older match cannot be lost behind a newer cursor.
    matches: tuple[tuple[str, float], ...] = ()


@dataclass(frozen=True)
class FaceitRating:
    rating: float
    swing: float


class RatingProvider(Protocol):
    def match_ratings(
        self, match_id: str, game_id: str
    ) -> dict[str, FaceitRating]: ...


def required_env(name: str) -> str:
    value = os.getenv(name, "").strip()
    if not value or value.lower() in {"change_me", "replace_me", "changeme"}:
        raise ConfigurationError(f"Required environment variable {name} is not set.")
    return value


def json_object_without_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ConfigurationError(f"Duplicate key in players file: {key}.")
        result[key] = value
    return result


def load_players_file(players_file: Path) -> dict[str, str]:
    """Load and validate a JSON object mapping FACEIT player IDs to nicknames."""
    try:
        with players_file.open("r", encoding="utf-8") as file_handle:
            payload = json.load(
                file_handle, object_pairs_hook=json_object_without_duplicates
            )
    except FileNotFoundError as exc:
        raise ConfigurationError(
            f"Players file not found: {players_file}. Copy players.example.json "
            "to players.json and edit it."
        ) from exc
    except json.JSONDecodeError as exc:
        raise ConfigurationError(
            f"Players file contains invalid JSON: {players_file} "
            f"(line {exc.lineno}, column {exc.colno})."
        ) from exc
    except UnicodeError as exc:
        raise ConfigurationError(
            f"Players file must be valid UTF-8: {players_file}."
        ) from exc
    except OSError as exc:
        raise ConfigurationError(f"Cannot read players file: {players_file}.") from exc

    if not isinstance(payload, dict):
        raise ConfigurationError("Players file must contain a JSON object.")

    players: dict[str, str] = {}
    for raw_player_id, raw_nickname in payload.items():
        if not isinstance(raw_player_id, str) or not isinstance(raw_nickname, str):
            raise ConfigurationError(
                "Every players file entry must map a player ID string to a "
                "nickname string."
            )

        try:
            player_id = str(UUID(raw_player_id.strip()))
        except ValueError as exc:
            raise ConfigurationError(
                f"Invalid FACEIT player ID in players file: {raw_player_id!r}."
            ) from exc

        nickname = raw_nickname.strip()
        if not nickname:
            raise ConfigurationError(
                f"Nickname is missing for FACEIT player {player_id}."
            )
        if "\n" in nickname or "\r" in nickname:
            raise ConfigurationError(
                f"Nickname for FACEIT player {player_id} contains a line break."
            )
        if player_id in players:
            raise ConfigurationError(
                f"Duplicate FACEIT player ID after UUID normalization: {player_id}."
            )

        players[player_id] = nickname

    if not players:
        raise ConfigurationError("Players file must contain at least one player.")
    return players


def parse_bool_env(name: str, *, default: bool) -> bool:
    raw_value = os.getenv(name)
    if raw_value is None:
        return default
    normalized = raw_value.strip().lower()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off"}:
        return False
    raise ConfigurationError(f"{name} must be true or false.")


def parse_float_env(
    name: str, *, default: float, minimum: float, maximum: float
) -> float:
    raw_value = os.getenv(name)
    if raw_value is None:
        return default
    try:
        value = float(raw_value)
    except ValueError as exc:
        raise ConfigurationError(f"{name} must be a number.") from exc
    if not minimum <= value <= maximum:
        raise ConfigurationError(
            f"{name} must be between {minimum:g} and {maximum:g}."
        )
    return value


def parse_int_env(
    name: str, *, default: int, minimum: int, maximum: int
) -> int:
    raw_value = os.getenv(name)
    if raw_value is None:
        return default
    try:
        value = int(raw_value)
    except ValueError as exc:
        raise ConfigurationError(f"{name} must be an integer.") from exc
    if not minimum <= value <= maximum:
        raise ConfigurationError(
            f"{name} must be between {minimum} and {maximum}."
        )
    return value


def normalize_flaresolverr_url(raw_value: str) -> str:
    endpoint = raw_value.strip().rstrip("/")
    if not endpoint:
        raise ConfigurationError("FLARESOLVERR_URL must not be empty.")
    if not endpoint.endswith("/v1"):
        endpoint += "/v1"

    parsed = urlsplit(endpoint)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ConfigurationError(
            "FLARESOLVERR_URL must be a valid http:// or https:// URL."
        )
    if parsed.query or parsed.fragment:
        raise ConfigurationError(
            "FLARESOLVERR_URL must not contain a query string or fragment."
        )
    return endpoint


def normalize_telegram_proxy_url(raw_value: str) -> str | None:
    proxy_url = raw_value.strip()
    if not proxy_url:
        return None

    parsed = urlsplit(proxy_url)
    if parsed.scheme.lower() not in {"http", "https", "socks5", "socks5h"}:
        raise ConfigurationError(
            "TELEGRAM_PROXY_URL must use http, https, socks5 or socks5h."
        )
    try:
        hostname = parsed.hostname
        port = parsed.port
    except ValueError as exc:
        raise ConfigurationError(
            "TELEGRAM_PROXY_URL contains an invalid port."
        ) from exc
    if not hostname or port is None or port <= 0:
        raise ConfigurationError(
            "TELEGRAM_PROXY_URL must contain a hostname and port."
        )
    if parsed.path not in {"", "/"} or parsed.query or parsed.fragment:
        raise ConfigurationError(
            "TELEGRAM_PROXY_URL must not contain a path, query or fragment."
        )
    return proxy_url


def build_http_session() -> requests.Session:
    retry = Retry(
        total=3,
        connect=3,
        read=3,
        status=3,
        backoff_factor=0.5,
        status_forcelist=(429, 500, 502, 503, 504),
        allowed_methods=frozenset({"GET"}),
        respect_retry_after_header=True,
        raise_on_status=False,
    )
    adapter = HTTPAdapter(max_retries=retry)
    session = requests.Session()
    # Telegram uses only the explicitly configured proxy, or a direct connection.
    session.trust_env = False
    session.mount("https://", adapter)
    session.headers.update({"User-Agent": f"faceit-telegram-match-bot/{VERSION}"})
    return session


class FaceitClient:
    def __init__(
        self, session: requests.Session, api_key: str, request_timeout: float
    ) -> None:
        self._session = session
        self._headers = {
            "Authorization": f"Bearer {api_key}",
            "Accept": "application/json",
        }
        self._request_timeout = request_timeout

    def _get_json(
        self, path: str, *, params: dict[str, Any] | None, operation: str
    ) -> dict[str, Any] | None:
        try:
            response = self._session.get(
                f"{FACEIT_API_BASE}{path}",
                headers=self._headers,
                params=params,
                timeout=self._request_timeout,
            )
        except requests.RequestException as exc:
            LOGGER.warning(
                "FACEIT request failed during %s (%s).",
                operation,
                type(exc).__name__,
            )
            return None

        if response.status_code != 200:
            LOGGER.warning(
                "FACEIT returned HTTP %s during %s.",
                response.status_code,
                operation,
            )
            return None

        try:
            payload = response.json()
        except requests.JSONDecodeError:
            LOGGER.warning("FACEIT returned invalid JSON during %s.", operation)
            return None

        if not isinstance(payload, dict):
            LOGGER.warning("FACEIT returned an unexpected payload during %s.", operation)
            return None
        return payload

    def latest_match(self, player_id: str, game_id: str) -> LatestMatchResult:
        payload = self._get_json(
            f"/players/{quote(player_id, safe='-')}/history",
            params={"game": game_id, "limit": 1},
            operation="player history lookup",
        )
        if payload is None:
            return LatestMatchResult(ok=False, match_id=None)

        items = payload.get("items")
        if not isinstance(items, list):
            LOGGER.warning("FACEIT player history has an unexpected format.")
            return LatestMatchResult(ok=False, match_id=None)
        if not items:
            return LatestMatchResult(ok=True, match_id=None)

        first_item = items[0]
        if not isinstance(first_item, dict) or not first_item.get("match_id"):
            LOGGER.warning("FACEIT player history does not contain a match ID.")
            return LatestMatchResult(ok=False, match_id=None)

        return LatestMatchResult(ok=True, match_id=str(first_item["match_id"]))

    def match_details(self, match_id: str) -> dict[str, Any] | None:
        return self._get_json(
            f"/matches/{quote(match_id, safe='-')}",
            params=None,
            operation="match details lookup",
        )

    def matches_since(self, player_id: str, game_id: str,
                      previous_match_id: str) -> MatchHistoryResult:
        """Read every completed match after the cursor, with bounded pagination.

        If a nonempty cursor cannot be found, fail rather than silently skipping
        matches or sending a player's entire history.
        """
        found: dict[str, float] = {}
        page_size = 100
        for offset in range(0, 10000, page_size):
            payload = self._get_json(
                f"/players/{quote(player_id, safe='-')}/history",
                params={"game": game_id, "limit": page_size, "offset": offset},
                operation="player history catch-up",
            )
            if payload is None or not isinstance(payload.get("items"), list):
                return MatchHistoryResult(ok=False)
            items = payload["items"]
            for item in items:
                if not isinstance(item, dict) or not isinstance(item.get("match_id"), str):
                    LOGGER.warning("FACEIT history contains an invalid match ID.")
                    return MatchHistoryResult(ok=False)
                match_id = item["match_id"]
                if match_id == previous_match_id:
                    return MatchHistoryResult(True, tuple(sorted(found.items(), key=lambda x: (x[1], x[0]))))
                if str(item.get("status", "")).lower() != "finished":
                    continue
                finished = finite_float(item.get("finished_at"))
                if not match_id or finished is None or finished <= 0:
                    LOGGER.warning("FACEIT history contains an invalid completion time.")
                    return MatchHistoryResult(ok=False)
                found[match_id] = finished
            if len(items) < page_size:
                if not previous_match_id:
                    return MatchHistoryResult(True, tuple(sorted(found.items(), key=lambda x: (x[1], x[0]))))
                LOGGER.warning("Saved FACEIT match cursor was not found; state preserved.")
                return MatchHistoryResult(ok=False)
        LOGGER.warning("FACEIT history catch-up exceeded its pagination limit; state preserved.")
        return MatchHistoryResult(ok=False)

    def match_stats(self, match_id: str) -> dict[str, Any] | None:
        return self._get_json(
            f"/matches/{quote(match_id, safe='-')}/stats",
            params=None,
            operation="match statistics lookup",
        )


def scoreboard_player_id(player: dict[str, Any]) -> Any:
    return player.get("player_id", player.get("playerId"))


def extract_faceit_ratings(
    payload: dict[str, Any], game_id: str
) -> dict[str, FaceitRating]:
    """Extract per-player FACEIT 2.0 rating fields from scoreboard-summary."""
    payload_data = payload.get("payload")
    if not isinstance(payload_data, dict):
        return {}
    game_data = payload_data.get(game_id)
    if not isinstance(game_data, dict):
        return {}
    teams = game_data.get("teams")
    if not isinstance(teams, list):
        return {}

    ratings: dict[str, FaceitRating] = {}
    for team in teams:
        if not isinstance(team, dict):
            continue
        team_players = team.get("players")
        if not isinstance(team_players, list):
            continue
        for player in team_players:
            if not isinstance(player, dict):
                continue
            try:
                player_id = str(UUID(str(scoreboard_player_id(player)).strip()))
            except ValueError:
                continue

            stats = player.get("stats")
            if not isinstance(stats, dict):
                continue
            rating = finite_float(stats.get("faceit_rating", stats.get("faceitRating")))
            swing = finite_float(stats.get("faceit_rating_swing", stats.get("faceitRatingSwing")))
            if rating is None or swing is None:
                continue
            ratings[player_id] = FaceitRating(rating=rating, swing=swing)
    return ratings


def finite_float(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def scoreboard_match_stats(
    payload: dict[str, Any], details: dict[str, Any], game_id: str,
) -> dict[str, Any] | None:
    """Convert a complete single-map scoreboard to the Data API stats shape."""
    data = payload.get("payload")
    if (payload.get("errors") or not isinstance(data, dict)
            or not details.get("match_id") or data.get("id") != details["match_id"]):
        return None
    game = data.get(game_id)
    teams = game.get("teams") if isinstance(game, dict) else None
    if not isinstance(teams, list) or len(teams) != 2:
        return None
    voting = details.get("voting", {})
    maps = voting.get("map", {}) if isinstance(voting, dict) else {}
    picks = maps.get("pick") if isinstance(maps, dict) else None
    if (str(details.get("best_of", 1)) != "1" or not isinstance(picks, list)
            or len(picks) != 1 or not isinstance(picks[0], str) or not picks[0]):
        return None
    results, factions = details.get("results"), details.get("teams")
    if not isinstance(results, dict) or not isinstance(factions, dict):
        return None
    scores = results.get("score")
    if not isinstance(scores, dict) or results.get("winner") not in {"faction1", "faction2"}:
        return None
    final_scores = [finite_float(scores.get(name)) for name in ("faction1", "faction2")]
    if any(value is None or value < 0 or not value.is_integer() for value in final_scores):
        return None

    converted = []
    seen_players: set[str] = set()
    for faction_name in ("faction1", "faction2"):
        faction = factions.get(faction_name)
        roster = faction.get("roster") if isinstance(faction, dict) else None
        if (not isinstance(roster, list) or not roster
                or any(not isinstance(player, dict) or not isinstance(player.get("player_id"), str)
                       or not player["player_id"] for player in roster)):
            return None
        roster_ids = {player["player_id"] for player in roster}
        if len(roster_ids) != len(roster):
            return None
        candidates = [team for team in teams if isinstance(team, dict)
                      and isinstance(team.get("players"), list)
                      and all(isinstance(player, dict) and isinstance(scoreboard_player_id(player), str)
                              for player in team["players"])
                      and {scoreboard_player_id(player) for player in team["players"]} == roster_ids]
        if len(candidates) != 1:
            return None
        players = []
        for player in candidates[0]["players"]:
            player_id, stats = scoreboard_player_id(player), player.get("stats")
            if player_id in seen_players or not isinstance(stats, dict):
                return None
            seen_players.add(player_id)
            kills, deaths, mvps = [finite_float(stats.get(key)) for key in ("kills", "deaths", "mvps")]
            kd, adr = finite_float(stats.get("kd")), finite_float(stats.get("adr"))
            if (any(value is None or value < 0 or not value.is_integer()
                    for value in (kills, deaths, mvps))
                    or kd is None or kd < 0 or adr is None or adr < 0):
                return None
            players.append({"player_id": player_id, "player_stats": {
                "Kills": str(int(kills)), "Deaths": str(int(deaths)),
                "MVPs": str(int(mvps)), "K/D Ratio": f"{kd:.2f}", "ADR": f"{adr:.1f}",
            }})
        converted.append({"team_stats": {
            "Team Win": "1" if results["winner"] == faction_name else "0",
        }, "players": players})
    return {"rounds": [{"match_id": details["match_id"], "round_stats": {
        "Map": picks[0], "Score": " / ".join(str(int(score)) for score in final_scores),
    }, "teams": converted}]}


def decode_flaresolverr_json(body: Any) -> dict[str, Any] | None:
    if isinstance(body, dict):
        return body
    if not isinstance(body, str) or not body.strip():
        return None

    document = body.strip()
    pre_match = re.search(
        r"<pre(?:\s[^>]*)?>(.*?)</pre>",
        document,
        flags=re.IGNORECASE | re.DOTALL,
    )
    if pre_match:
        document = html.unescape(pre_match.group(1))

    try:
        payload = json.loads(document)
    except json.JSONDecodeError:
        return None
    return payload if isinstance(payload, dict) else None


class ScoreboardChallenge(Exception):
    """The scoreboard returned a Cloudflare challenge instead of match data."""


class FaceitScoreboardClient:
    """Fetch scoreboard data directly, with an optional browser fallback."""

    SESSION_PREFIX = "faceit-bot-"
    SCOREBOARD_REQUEST_ATTEMPTS = 2
    SCOREBOARD_REQUEST_RETRY_SECONDS = 5.0

    def __init__(
        self,
        session: requests.Session,
        endpoint: str,
        max_timeout_ms: int,
        cleanup_stale_sessions: bool = False,
        cache_file: Path | None = None,
        *,
        curl_cffi_enabled: bool = False,
        flaresolverr_enabled: bool = True,
        request_timeout: float = 15.0,
    ) -> None:
        self._session = session
        self._endpoint = endpoint
        self._max_timeout_ms = max_timeout_ms
        self._api_timeout = max(60.0, max_timeout_ms / 1000.0 + 30.0)
        self._cleanup_stale_sessions = cleanup_stale_sessions
        self._session_inventory_checked = False
        self._session_creation_attempted = False
        self._session_id: str | None = None
        self._cache_file = cache_file
        self._cooldown_file = cache_file.with_name("scoreboard_retry.json") if cache_file else None
        self._retry_at = 0.0
        self._challenge_count = 0
        if self._cooldown_file and self._cooldown_file.exists():
            try:
                saved = json.loads(self._cooldown_file.read_text())
                self._retry_at = finite_float(saved["until"]) or 0
                count = saved.get("challenges", 0)
                if isinstance(count, int) and 0 < count <= 3 and time.time() < self._retry_at + 3600:
                    self._challenge_count = count
            except (OSError, ValueError, KeyError, TypeError):
                LOGGER.warning("Invalid scoreboard cooldown file.")
        self._rating_cache = self._load_rating_cache()
        self._scoreboard_payloads: dict[str, dict[str, Any]] = {}
        self._curl_cffi_enabled = curl_cffi_enabled
        self._flaresolverr_enabled = flaresolverr_enabled
        self._request_timeout = request_timeout
        self._curl_session: curl_requests.Session | None = None

    def _load_rating_cache(self) -> dict[str, dict[str, FaceitRating]]:
        if self._cache_file is None or not self._cache_file.exists():
            return {}
        try:
            payload = json.loads(self._cache_file.read_text())
            cache = {}
            if not isinstance(payload, dict):
                raise ValueError('Invalid rating cache')
            for key, values in payload.items():
                if not isinstance(key, str) or not isinstance(values, dict):
                    raise ValueError('Invalid rating cache')
                parsed = {}
                for pid, item in values.items():
                    if not isinstance(pid, str) or not isinstance(item, dict):
                        raise ValueError('Invalid cached player')
                    rating, swing = finite_float(item.get('rating')), finite_float(item.get('swing'))
                    if rating is None or swing is None:
                        raise ValueError('Invalid cached rating')
                    parsed[pid] = FaceitRating(rating, swing)
                cache[key] = parsed
            return cache
        except (OSError, ValueError, TypeError):
            LOGGER.warning('Rating cache could not be read; fetching fresh data.')
            return {}

    def _remember_ratings(self, key: str, values: dict[str, FaceitRating]) -> dict[str, FaceitRating]:
        combined = dict(self._rating_cache.get(key, {}))
        combined.update(values)
        self._rating_cache[key] = combined
        if self._cache_file is not None and values:
            payload = {k: {pid: {'rating': r.rating, 'swing': r.swing} for pid, r in v.items()}
                       for k, v in self._rating_cache.items()}
            try:
                save_state(self._cache_file, payload)
                self._cache_file.chmod(0o600)
            except (StateError, OSError):
                LOGGER.warning('Could not persist Rating cache; current values retained in memory.')
        return combined

    def _api_call(
        self,
        payload: dict[str, Any],
        *,
        operation: str,
        read_timeout: float | None = None,
    ) -> dict[str, Any] | None:
        LOGGER.info("FlareSolverr: %s started.", operation)
        started = time.monotonic()
        try:
            response = self._session.post(
                self._endpoint,
                json=payload,
                headers={"Content-Type": "application/json"},
                timeout=(10, read_timeout or self._api_timeout),
            )
        except requests.RequestException as exc:
            LOGGER.warning(
                "FlareSolverr request failed during %s after %.1fs (%s).",
                operation,
                time.monotonic() - started,
                type(exc).__name__,
            )
            return None

        elapsed = time.monotonic() - started
        try:
            result = response.json()
        except ValueError:
            LOGGER.warning(
                "FlareSolverr returned invalid JSON during %s: HTTP %s in %.1fs.",
                operation,
                response.status_code,
                elapsed,
            )
            return None

        if not isinstance(result, dict):
            LOGGER.warning(
                "FlareSolverr returned an unexpected payload during %s.", operation
            )
            return None

        if response.status_code != 200 or result.get("status") != "ok":
            message = " ".join(str(result.get("message", "unknown error")).split())
            LOGGER.warning(
                "FlareSolverr failed during %s: HTTP %s in %.1fs, message=%s.",
                operation,
                response.status_code,
                elapsed,
                message[:300],
            )
            return None

        LOGGER.info("FlareSolverr: %s completed in %.1fs.", operation, elapsed)
        return result

    def _list_sessions(self) -> list[str] | None:
        result = self._api_call(
            {"cmd": "sessions.list"},
            operation="session inventory",
            read_timeout=45.0,
        )
        if result is None:
            return None

        sessions = result.get("sessions")
        if not isinstance(sessions, list):
            LOGGER.warning("FlareSolverr returned an invalid session inventory.")
            return None
        return [session_id for session_id in sessions if isinstance(session_id, str)]

    def _destroy_named_session(self, session_id: str, *, operation: str) -> bool:
        result = self._api_call(
            {"cmd": "sessions.destroy", "session": session_id},
            operation=operation,
            read_timeout=45.0,
        )
        return result is not None

    def _cleanup_owned_sessions(self) -> bool:
        sessions = self._list_sessions()
        if sessions is None:
            return False

        owned_sessions = [
            session_id
            for session_id in sessions
            if session_id.startswith(self.SESSION_PREFIX)
        ]
        all_removed = True
        for session_id in owned_sessions:
            if not self._destroy_named_session(
                session_id,
                operation="stale session cleanup",
            ):
                all_removed = False

        LOGGER.info(
            "FlareSolverr session inventory checked: total=%s, "
            "owned_stale=%s, prefix=%s.",
            len(sessions),
            len(owned_sessions),
            self.SESSION_PREFIX,
        )
        return all_removed

    def _ensure_session(self) -> bool:
        if self._session_id:
            return True

        if self._cleanup_stale_sessions and not self._session_inventory_checked:
            if not self._cleanup_owned_sessions():
                LOGGER.warning(
                    "A new FlareSolverr session will not be created because "
                    "stale FACEIT sessions could not be inventoried or removed."
                )
                return False
            self._session_inventory_checked = True

        requested_id = f"{self.SESSION_PREFIX}{os.getpid()}-{uuid4().hex[:8]}"
        self._session_creation_attempted = True
        result = self._api_call(
            {"cmd": "sessions.create", "session": requested_id},
            operation="session creation",
            read_timeout=45.0,
        )
        if result is None:
            # sessions.create may leave Chrome running even when its API call
            # fails, so the next attempt must inventory the prefix again.
            self._session_inventory_checked = False
            return False

        self._session_id = str(result.get("session") or requested_id)
        LOGGER.info("Created a private FlareSolverr session for FACEIT.")
        return True

    def _get_solution(
        self, url: str, *, operation: str
    ) -> dict[str, Any] | None:
        if not self._ensure_session():
            return None

        result = self._api_call(
            {
                "cmd": "request.get",
                "session": self._session_id,
                "session_ttl_minutes": 10,
                "url": url,
                "maxTimeout": self._max_timeout_ms,
            },
            operation=operation,
        )
        if result is None:
            return None

        solution = result.get("solution")
        if not isinstance(solution, dict):
            LOGGER.warning("FlareSolverr returned no solution during %s.", operation)
            return None
        if int(finite_float(solution.get("status")) or 0) != 200:
            LOGGER.warning(
                "FACEIT returned HTTP %s through FlareSolverr during %s.",
                solution.get("status"),
                operation,
            )
            return None
        return solution

    def _get_scoreboard_solution(
        self,
        scoreboard_url: str,
    ) -> dict[str, Any] | None:
        for request_attempt in range(1, self.SCOREBOARD_REQUEST_ATTEMPTS + 1):
            solution = self._get_solution(
                scoreboard_url,
                operation=(
                    "FACEIT scoreboard lookup "
                    f"(request {request_attempt}/{self.SCOREBOARD_REQUEST_ATTEMPTS})"
                ),
            )
            if solution is not None:
                payload = decode_flaresolverr_json(solution.get("response"))
                errors = payload.get("errors") if payload is not None else None
                if errors:
                    error_items = errors if isinstance(errors, list) else []
                    codes = sorted({
                        str(item.get("code")) for item in error_items
                        if isinstance(item, dict)
                        and re.fullmatch(r"[A-Za-z0-9_-]{1,64}", str(item.get("code", "")))
                    })
                    LOGGER.warning("FACEIT scoreboard returned API errors: %s.",
                                   ", ".join(codes) or "unknown")
                    if any(isinstance(item, dict) and "not available for anonymous users"
                           in str(item.get("message", "")).lower() for item in error_items):
                        LOGGER.warning(
                            "FACEIT requires a signed-in account for this scoreboard; "
                            "this is an access error, not pending Rating/Swing calculation."
                        )
                        return None
                elif payload is not None and isinstance(payload.get("payload"), dict):
                    return solution
                else:
                    LOGGER.warning("FACEIT scoreboard response is not valid statistics JSON; lookup unsuccessful.")
            if request_attempt < self.SCOREBOARD_REQUEST_ATTEMPTS:
                LOGGER.warning(
                    "FACEIT scoreboard lookup failed; retrying in %.0f seconds "
                    "without replacing the FlareSolverr session.",
                    self.SCOREBOARD_REQUEST_RETRY_SECONDS,
                )
                time.sleep(self.SCOREBOARD_REQUEST_RETRY_SECONDS)
        return None

    def _rate_limited(self, retry_after: str | None) -> None:
        now = time.time()
        if retry_after and re.fullmatch(r"[0-9]{1,10}", retry_after):
            delay = int(retry_after)
        else:
            try:
                delay = parsedate_to_datetime(retry_after or "").timestamp() - now
            except (ValueError, TypeError, OverflowError, OSError):
                delay = 600
        self._retry_at = now + max(300, delay)
        LOGGER.warning("Scoreboard rate limit: pausing both sources for %.0fs.", self._retry_at - now)
        self._challenge_count = 0
        self._save_cooldown()

    def _save_cooldown(self) -> None:
        if self._cooldown_file:
            try:
                save_state(self._cooldown_file, {
                    "until": self._retry_at, "challenges": self._challenge_count,
                })
            except (OSError, StateError):
                LOGGER.warning("Could not save scoreboard cooldown.")

    def scoreboard_paused(self) -> bool:
        return self._curl_cffi_enabled and time.time() < self._retry_at

    def _curl_scoreboard(self, match_id: str, game_id: str, base: str) -> dict[str, Any] | None:
        url = (
            f"{base}/statistics/v1/"
            f"{quote(game_id, safe='-_')}/matches/"
            f"{quote(match_id, safe='-')}/scoreboard-summary?statsType=2"
        )
        started = time.monotonic()
        try:
            if self._curl_session is None:
                self._curl_session = curl_requests.Session(
                    impersonate="firefox",
                    trust_env=False,
                    curl_options={CurlOpt.IPRESOLVE: 1},
                )
            response = self._curl_session.get(
                url,
                headers={"Accept": "application/json", "Origin": FACEIT_WEB_BASE,
                         "Referer": f"{FACEIT_WEB_BASE}/"},
                timeout=(10, self._request_timeout),
            )
        except curl_requests.RequestsError as exc:
            LOGGER.warning("%s network error for %s (%s).", base, match_id, type(exc).__name__)
            return None

        LOGGER.info("%s scoreboard lookup for match %s: HTTP %s in %.2fs.",
                    base, match_id, response.status_code, time.monotonic() - started)
        if response.status_code == 429:
            self._rate_limited(response.headers.get("Retry-After"))
            return None
        headers = getattr(response, "headers", {})
        if (headers.get("cf-mitigated", "").lower() == "challenge"
                or (response.status_code in (200, 403, 503)
                    and "text/html" in headers.get("content-type", "").lower()
                    and "/cdn-cgi/challenge-platform/" in response.text)):
            LOGGER.warning("%s Cloudflare challenge for match %s.", base, match_id)
            raise ScoreboardChallenge
        if response.status_code != 200:
            return None
        try:
            payload = response.json()
        except ValueError:
            LOGGER.warning("%s invalid JSON for %s.", base, match_id)
            return None
        data = payload.get("payload") if isinstance(payload, dict) else None
        game = data.get(game_id) if isinstance(data, dict) else None
        if isinstance(payload, dict) and payload.get("errors"):
            errors = payload["errors"]
            codes = [str(e["code"]) for e in errors if isinstance(e, dict)
                     and re.fullmatch(r"[A-Za-z0-9_-]{1,64}", str(e.get("code", "")))
                     ] if isinstance(errors, list) else []
            LOGGER.warning("%s FACEIT API error for %s: %s.", base, match_id, codes or "unknown")
            return None
        teams = game.get("teams") if isinstance(game, dict) else None
        if (not teams or not isinstance(teams, list) or data.get("id") != match_id
                or any(not isinstance(team, dict) or not isinstance(team.get("players"), list)
                       or not team["players"] for team in teams)):
            LOGGER.warning("%s invalid scoreboard structure or match ID for %s.", base, match_id)
            return None
        for team in teams:
            for player in team["players"]:
                if not isinstance(player, dict) or not isinstance(player.get("stats"), dict):
                    LOGGER.warning("%s invalid player structure for %s.", base, match_id)
                    return None
                try:
                    UUID(str(scoreboard_player_id(player)).strip())
                except ValueError:
                    LOGGER.warning("%s invalid player ID for %s.", base, match_id)
                    return None
                stats = player["stats"]
                for key, alias in (("faceit_rating", "faceitRating"),
                                   ("faceit_rating_swing", "faceitRatingSwing")):
                    value = stats.get(key, stats.get(alias))
                    if value is not None and finite_float(value) is None:
                        LOGGER.warning("%s invalid %s for %s.", base, key, match_id)
                        return None
        return payload

    def _match_scoreboard(self, match_id: str, game_id: str) -> dict[str, Any] | None:
        cache_key = game_id + '/' + match_id
        if cache_key in self._scoreboard_payloads:
            return self._scoreboard_payloads[cache_key]
        scoreboard_url = (
            f"{FACEIT_WEB_BASE}/api/statistics/v1/"
            f"{quote(game_id, safe='-_')}/matches/"
            f"{quote(match_id, safe='-')}/scoreboard-summary?statsType=2"
        )
        payload = None
        if self._curl_cffi_enabled:
            sources = (FACEIT_STATS_API_BASE, FACEIT_WEB_BASE + "/api")
            challenges = 0
            for base in sources:
                if time.time() < self._retry_at:
                    LOGGER.info("Scoreboard cooldown active for %s.", match_id)
                    return None
                try:
                    payload = self._curl_scoreboard(match_id, game_id, base)
                except ScoreboardChallenge:
                    challenges += 1
                    continue
                if payload is not None:
                    if self._challenge_count:
                        self._challenge_count = 0
                        self._retry_at = 0
                        self._save_cooldown()
                    break
            if challenges == len(sources):
                self._challenge_count = min(3, self._challenge_count + 1)
                delay = RATING_CHECK_INTERVAL_SECONDS * self._challenge_count
                self._retry_at = time.time() + delay
                self._save_cooldown()
                LOGGER.warning("Both scoreboard sources challenged; pausing for %ss.", delay)
                return None
            if time.time() < self._retry_at:
                return None
        if payload is None and self._flaresolverr_enabled:
            if self._curl_cffi_enabled:
                LOGGER.info("Falling back to FlareSolverr for match %s.", match_id)
            solution = self._get_scoreboard_solution(scoreboard_url)
            payload = decode_flaresolverr_json(solution.get("response")) if solution else None
        if payload is not None:
            self._scoreboard_payloads[cache_key] = payload
        return payload

    def match_stats(
        self, match_id: str, game_id: str, details: dict[str, Any],
    ) -> dict[str, Any] | None:
        LOGGER.info("Looking up fallback FACEIT statistics for match %s.", match_id)
        payload = self._match_scoreboard(match_id, game_id)
        stats = scoreboard_match_stats(payload, details, game_id) if payload else None
        if stats is None:
            LOGGER.warning("No complete fallback statistics for match %s.", match_id)
        return stats

    def match_ratings(
        self, match_id: str, game_id: str
    ) -> dict[str, FaceitRating]:
        LOGGER.info("Looking up FACEIT Rating/Swing for match %s.", match_id)
        payload = self._match_scoreboard(match_id, game_id)
        cache_key = game_id + '/' + match_id
        if payload is None:
            self._destroy_session()
            cached = dict(self._rating_cache.get(cache_key, {}))
            if cached:
                LOGGER.info('Using saved FACEIT Rating/Swing for %s player(s).', len(cached))
            return cached
        fresh = extract_faceit_ratings(payload, game_id)
        if not fresh:
            LOGGER.info("Scoreboard available, no complete Rating/Swing pairs for %s.", match_id)
        ratings = self._remember_ratings(cache_key, fresh)
        LOGGER.info("Loaded FACEIT Rating and Swing for %s player(s), match %s.", len(ratings), match_id)
        return ratings

    def _destroy_session(self) -> None:
        session_id = self._session_id
        self._session_id = None
        if not session_id:
            return

        if not self._destroy_named_session(
            session_id,
            operation="session cleanup",
        ):
            self._session_inventory_checked = False

    def close(self) -> None:
        try:
            self._destroy_session()
            if self._cleanup_stale_sessions and self._session_creation_attempted:
                self._cleanup_owned_sessions()
            self._session_creation_attempted = False
        finally:
            if self._curl_session is not None:
                self._curl_session.close()
                self._curl_session = None


# Preserve the existing browser-only constructor used by operator scripts.
FlareSolverrClient = FaceitScoreboardClient


def build_scoreboard_client(
    config: Config, session: requests.Session,
) -> FaceitScoreboardClient | None:
    if not config.curl_cffi_enabled and not config.flaresolverr_enabled:
        return None
    return FaceitScoreboardClient(
        session,
        config.flaresolverr_url,
        config.flaresolverr_max_timeout_ms,
        cleanup_stale_sessions=True,
        cache_file=config.state_file.with_name("faceit_ratings.json"),
        curl_cffi_enabled=config.curl_cffi_enabled,
        flaresolverr_enabled=config.flaresolverr_enabled,
        request_timeout=config.request_timeout,
    )


class TelegramMessageNotFound(Exception):
    """Telegram confirmed that the original edit target no longer exists."""


class TelegramClient:
    def __init__(
        self,
        session: requests.Session,
        bot_token: str,
        chat_id: str,
        request_timeout: float,
        proxy_url: str | None = None,
    ) -> None:
        self._session = session
        self._bot_token = bot_token
        self._chat_id = chat_id
        self._request_timeout = request_timeout
        self._proxy_url = proxy_url

    def send_message(self, text: str) -> int | None:
        result = self._message_request("sendRichMessage", text)
        message = result.get("result") if result else None
        message_id = message.get("message_id") if isinstance(message, dict) else None
        if type(message_id) is int and message_id > 0:
            return message_id
        if result is not None:
            LOGGER.error("Telegram returned no valid message ID.")
        return None

    def edit_message(self, message_id: int, text: str, *, chat_id: str) -> bool:
        return self._message_request(
            "editMessageText", text, message_id=message_id, chat_id=chat_id
        ) is not None

    def _message_request(
        self, method: str, text: str, *, message_id: int | None = None,
        chat_id: str | None = None,
    ) -> dict[str, Any] | None:
        # The token is part of the Telegram Bot API URL. Never log this URL or
        # the raw exception message, because either can disclose the token.
        url = f"{TELEGRAM_API_BASE}/bot{self._bot_token}/{method}"
        payload = {
            "chat_id": chat_id if chat_id is not None else self._chat_id,
            "rich_message": {"html": text},
        }
        if message_id is not None:
            payload["message_id"] = message_id

        request_options: dict[str, Any] = {
            "json": payload,
            "timeout": self._request_timeout,
        }
        if self._proxy_url is not None:
            request_options["proxies"] = {"https": self._proxy_url}

        try:
            response = self._session.post(url, **request_options)
        except requests.RequestException as exc:
            LOGGER.error("Telegram request failed (%s).", type(exc).__name__)
            return None

        try:
            result = response.json()
        except ValueError:
            LOGGER.error("Telegram returned invalid JSON.")
            return None

        if (method == "editMessageText" and response.status_code == 400
                and isinstance(result, dict) and result.get("ok") is False
                and str(result.get("description", "")).strip().lower() in {
                    "bad request: message to edit not found", "message to edit not found",
                }):
            raise TelegramMessageNotFound(message_id)
        # An edit may have succeeded before a previous HTTP response was lost.
        if (method == "editMessageText" and response.status_code == 400
                and isinstance(result, dict)
                and "message is not modified" in str(result.get("description", "")).lower()):
            return {"ok": True}
        if response.status_code != 200 or not isinstance(result, dict) or not result.get("ok"):
            LOGGER.error("Telegram rejected %s (HTTP %s).", method, response.status_code)
            return None
        return result


def valid_pending_messages(value: Any) -> bool:
    if not isinstance(value, dict):
        return False
    for match_id, item in value.items():
        if not isinstance(match_id, str) or not isinstance(item, dict):
            return False
        if (type(item.get("message_id")) is not int or item["message_id"] <= 0
                or finite_float(item.get("sent_at")) is None
                or ("last_rating_check" in item and finite_float(item["last_rating_check"]) is None)
                or not all(isinstance(item.get(key), str) for key in
                           ("chat_id", "game_id", "timezone", "last_text"))):
            return False
        if not all(isinstance(item.get(key), dict) for key in
                   ("details", "stats", "players", "ratings")):
            return False
        if not item["players"] or not all(
            isinstance(pid, str) and isinstance(name, str)
            for pid, name in item["players"].items()
        ):
            return False
        try:
            ZoneInfo(item["timezone"])
        except (ValueError, ZoneInfoNotFoundError):
            return False
        for pid, rating in item["ratings"].items():
            if (not isinstance(pid, str) or not isinstance(rating, dict)
                    or finite_float(rating.get("rating")) is None
                    or finite_float(rating.get("swing")) is None):
                return False
    return True


def load_state(state_file: Path) -> tuple[dict[str, Any], bool]:
    if not state_file.exists():
        return {}, True

    try:
        with state_file.open("r", encoding="utf-8") as file_handle:
            payload = json.load(file_handle)
    except (OSError, json.JSONDecodeError) as exc:
        raise StateError(
            f"Cannot safely read state file {state_file}. Fix or restore it first."
        ) from exc

    if not isinstance(payload, dict) or not all(
        isinstance(key, str) and (
            valid_pending_messages(value) if key == PENDING_MESSAGES_KEY
            else (isinstance(value, list) and all(isinstance(mid, str) and mid for mid in value)
                  and len(value) == len(set(value))) if key == SENT_MATCHES_KEY
            else isinstance(value, str)
        )
        for key, value in payload.items()
    ):
        raise StateError(f"State file {state_file} has an unexpected format.")

    # Older versions alternated layouts; preserve match history and update jobs,
    # but discard obsolete presentation metadata on the next state write.
    payload.pop("__next_message_layout__", None)
    for item in payload.get(PENDING_MESSAGES_KEY, {}).values():
        item.pop("layout", None)
    return dict(payload), False


def save_state(state_file: Path, state: dict[str, Any]) -> None:
    try:
        state_file.parent.mkdir(parents=True, exist_ok=True)
        descriptor, temporary_name = tempfile.mkstemp(
            dir=state_file.parent,
            prefix=f".{state_file.name}.",
            suffix=".tmp",
            text=True,
        )
    except OSError as exc:
        raise StateError(f"Cannot prepare state file {state_file}.") from exc

    temporary_path = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as file_handle:
            json.dump(
                state,
                file_handle,
                ensure_ascii=False,
                indent=2,
                sort_keys=False,
            )
            file_handle.write("\n")
            file_handle.flush()
            os.fsync(file_handle.fileno())
        os.chmod(temporary_path, 0o600)
        os.replace(temporary_path, state_file)
    except OSError as exc:
        try:
            temporary_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise StateError(f"Cannot write state file {state_file}.") from exc


def format_time(unix_timestamp: Any, app_timezone: ZoneInfo) -> str:
    try:
        timestamp = float(unix_timestamp)
        if timestamp <= 0:
            return "Неизвестно"
        value = datetime.fromtimestamp(timestamp, tz=timezone.utc).astimezone(
            app_timezone
        )
    except (OSError, OverflowError, TypeError, ValueError):
        return "Неизвестно"
    return value.strftime("%H:%M")


def format_duration(seconds: Any) -> str:
    try:
        total_seconds = max(0, int(float(seconds)))
    except (TypeError, ValueError):
        return "Неизвестно"
    minutes, remaining_seconds = divmod(total_seconds, 60)
    return f"{minutes}м {remaining_seconds}с"


def escaped(value: Any) -> str:
    return html.escape(str(value), quote=True)


def format_faceit_rating(rating: FaceitRating | None) -> str:
    if rating is None:
        return "<td>—</td><td>—</td>"
    # Classify the displayed value so rounding cannot contradict the marker.
    rating_text = f"{rating.rating:.2f}"
    displayed_rating = float(rating_text)
    if displayed_rating >= 1.80:
        rating_marker = "🟠"
    elif displayed_rating >= 1.30:
        rating_marker = "🟢"
    elif displayed_rating >= 1.00:
        rating_marker = "⚪"
    else:
        rating_marker = "🔴"
    swing_percent = rating.swing * 100
    if round(swing_percent, 2) == 0:
        swing_percent = 0.0
    if swing_percent < 0:
        swing_marker = "🔻 "
    elif swing_percent > 0:
        swing_marker = "💚 "
    else:
        swing_marker = ""
    return (
        f"<td>{rating_marker} {rating_text}</td>"
        f"<td>{swing_marker}{swing_percent:+.2f}%</td>"
    )


def build_message(
    match_id: str,
    match_details: dict[str, Any],
    stats_data: dict[str, Any],
    players: dict[str, str],
    game_id: str,
    app_timezone: ZoneInfo,
    faceit_ratings: dict[str, FaceitRating] | None = None,
    rating_status: str | None = None,
) -> str | None:
    rounds = stats_data.get("rounds")
    if not isinstance(rounds, list) or not rounds or not isinstance(rounds[0], dict):
        LOGGER.warning("FACEIT match statistics do not contain round data.")
        return None

    round_info = rounds[0]
    round_stats = round_info.get("round_stats")
    if not isinstance(round_stats, dict):
        round_stats = {}

    map_name = str(round_stats.get("Map", "Unknown Map"))
    if map_name.startswith("de_"):
        map_name = map_name[3:]
    map_name = map_name.capitalize()

    raw_score = str(round_stats.get("Score", "0 / 0"))
    match_score = re.sub(r"\s*/\s*", ":", raw_score)

    started_at = match_details.get("started_at")
    finished_at = match_details.get("finished_at")
    start_text = format_time(started_at, app_timezone)
    end_text = format_time(finished_at, app_timezone)

    duration_text = "Неизвестно"
    try:
        if float(started_at) > 0 and float(finished_at) >= float(started_at):
            duration_text = format_duration(float(finished_at) - float(started_at))
    except (TypeError, ValueError):
        pass

    teams = round_info.get("teams")
    if not isinstance(teams, list):
        LOGGER.warning("FACEIT match statistics do not contain team data.")
        return None

    visible_ids = tracked_match_players(stats_data, players)
    show_ratings = any(pid in (faceit_ratings or {}) for pid in visible_ids)
    missing = any(pid not in (faceit_ratings or {}) for pid in visible_ids)
    player_order = {player_id: index for index, player_id in enumerate(players)}
    player_blocks: list[tuple[float, int, str]] = []
    tracked_player_wins: dict[str, bool] = {}
    for team in teams:
        if not isinstance(team, dict):
            continue
        team_stats = team.get("team_stats")
        if not isinstance(team_stats, dict):
            team_stats = {}
        is_win = str(team_stats.get("Team Win", "0")) == "1"

        team_players = team.get("players")
        if not isinstance(team_players, list):
            continue
        for player in team_players:
            if not isinstance(player, dict):
                continue
            player_id = str(player.get("player_id", ""))
            if player_id not in players:
                continue
            tracked_player_wins[player_id] = is_win

            player_stats = player.get("player_stats")
            if not isinstance(player_stats, dict):
                player_stats = {}
            nickname = escaped(players[player_id])
            player_rating = (faceit_ratings or {}).get(player_id)
            rating_line = format_faceit_rating(player_rating) if show_ratings else ""
            kd_value = finite_float(player_stats.get("K/D Ratio"))
            sort_value = (
                player_rating.rating
                if player_rating is not None
                else (kd_value if kd_value is not None else 0.0)
            )

            player_block = (
                f"<tr><td>{nickname}</td>{rating_line}"
                f"<td>{escaped(player_stats.get('Kills', '0'))}/"
                f"{escaped(player_stats.get('Deaths', '0'))}</td>"
                f"<td>{escaped(player_stats.get('K/D Ratio', '0.0'))}</td>"
                f"<td>{escaped(player_stats.get('ADR', '0'))}</td>"
                f"<td>{escaped(player_stats.get('MVPs', '0'))}</td></tr>"
            )
            player_blocks.append((sort_value, player_order[player_id], player_block))

    if not player_blocks:
        LOGGER.warning("No configured players were found in the match statistics.")
        return None

    player_blocks.sort(key=lambda item: (-item[0], item[1]))

    match_is_win = next(
        (
            tracked_player_wins[player_id]
            for player_id in players
            if player_id in tracked_player_wins
        ),
        None,
    )
    if match_is_win is None:
        LOGGER.warning("Could not determine the result for a configured player.")
        return None
    match_result = (
        "🟢 <b>ПОБЕДА</b> 🎉" if match_is_win else "🔴 <b>ПОРАЖЕНИЕ</b> 😡"
    )

    room_url = (
        f"https://www.faceit.com/ru/{quote(game_id, safe='-_')}/room/"
        f"{quote(match_id, safe='-')}/scoreboard"
    )
    rating_columns = "<th>Rating</th><th>Swing</th>" if show_ratings else ""
    status_note = f"<p>{escaped(rating_status)}</p>" if missing and rating_status else ""
    table_header = (
        f'<table bordered striped compact><tr><th>Игрок</th>{rating_columns}'
        '<th>K/D</th><th>K/D Ratio</th><th>ADR</th><th>MVP</th></tr>'
    )
    return (
        f"<h2>🎮 {escaped(map_name)} · {escaped(match_score)}</h2>"
        f"<p>⏱ {escaped(start_text)}–{escaped(end_text)} · {escaped(duration_text)}<br>"
        f"🏁 Результат: {match_result}</p>"
        f"{table_header}"
        f"{''.join(block for _, _, block in player_blocks)}</table>{status_note}"
        f"<p>🔗 <a href=\"{escaped(room_url)}\">Открыть scoreboard</a></p>"
    )


def ratings_for_match(
    provider: RatingProvider | None, match_id: str, game_id: str,
) -> dict[str, FaceitRating]:
    if provider is None:
        return {}
    try:
        return provider.match_ratings(match_id, game_id)
    except Exception as exc:
        LOGGER.warning("Optional Rating lookup failed for %s (%s).", match_id, type(exc).__name__)
        return {}


def tracked_match_players(stats: dict[str, Any], players: dict[str, str]) -> dict[str, str]:
    rounds = stats.get("rounds")
    if not isinstance(rounds, list) or not rounds or not isinstance(rounds[0], dict):
        return {}
    teams = rounds[0].get("teams")
    if not isinstance(teams, list):
        return {}
    present = set()
    for team in teams:
        if not isinstance(team, dict) or not isinstance(team.get("players"), list):
            continue
        for player in team["players"]:
            if isinstance(player, dict):
                present.add(str(player.get("player_id", "")))
    return {pid: name for pid, name in players.items() if pid in present}


def update_pending_messages(
    config: Config, state: dict[str, Any], match_ids: list[str],
    telegram: TelegramClient, provider: RatingProvider | None,
) -> bool:
    pending = state.get(PENDING_MESSAGES_KEY, {})
    success = True
    for match_id in match_ids:
        item = pending[match_id]
        now = time.time()
        expired = now >= float(item["sent_at"]) + RATING_UPDATE_WINDOW_SECONDS
        ratings = {
            pid: FaceitRating(float(values["rating"]), float(values["swing"]))
            for pid, values in item["ratings"].items()
        }
        if not expired and not all(pid in ratings for pid in item["players"]):
            # A webhook may wake us between cron runs. Keep each match on its
            # own cadence, including after a restart or an unsuccessful lookup.
            last = float(item.get("last_rating_check", item["sent_at"]))
            if now < last + RATING_CHECK_INTERVAL_SECONDS:
                continue
            if isinstance(provider, FaceitScoreboardClient) and provider.scoreboard_paused():
                continue
            item["last_rating_check"] = now
            ratings.update(ratings_for_match(provider, match_id, item["game_id"]))
        complete = all(pid in ratings for pid in item["players"])
        status = None if complete else (
            "Rating и Swing недоступны" if expired else RATING_WAITING
        )
        text = build_message(
            match_id, item["details"], item["stats"], item["players"],
            item["game_id"], ZoneInfo(item["timezone"]), ratings, status,
        )
        if text is None:
            raise StateError(f"Cannot rebuild pending message for match {match_id}.")
        # Preserve partial results even if a later lookup or Telegram edit fails.
        item["ratings"] = {
            pid: {"rating": rating.rating, "swing": rating.swing}
            for pid, rating in ratings.items() if pid in item["players"]
        }
        if text != item["last_text"]:
            try:
                edited = telegram.edit_message(item["message_id"], text, chat_id=item["chat_id"])
            except TelegramMessageNotFound:
                del pending[match_id]
                save_state(config.state_file, state)
                LOGGER.info("Stopped updates for missing Telegram message %s, match %s.",
                            item["message_id"], match_id)
                continue
            if not edited:
                save_state(config.state_file, state)
                success = False
                continue
            item["last_text"] = text
            LOGGER.info("Updated notification for match %s.", match_id)
        if complete or expired:
            del pending[match_id]
            LOGGER.info("Finished Rating updates for match %s (%s).",
                        match_id, "complete" if complete else "expired")
        save_state(config.state_file, state)
    return success


def run_once(
    config: Config,
    faceit: FaceitClient,
    telegram: TelegramClient,
    flaresolverr: RatingProvider | None = None,
    *, ratings_only: bool = False,
) -> int:
    # Hold the lock through browser cleanup as well as state updates.
    lock_path = config.state_file.with_suffix(config.state_file.suffix + ".lock")
    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        lock_file = lock_path.open("a")
    except OSError as exc:
        raise StateError(f"Cannot open state lock {lock_path}.") from exc
    with lock_file as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            LOGGER.info("Another bot run is active; skipping this check.")
            return 0
        try:
            if ratings_only:
                state, _ = load_state(config.state_file)
                pending = list(state.get(PENDING_MESSAGES_KEY, {}))
                if not pending:
                    return 0
                ok = update_pending_messages(config, state, pending, telegram, flaresolverr)
                return 0 if ok else 1
            return _run_once(config, faceit, telegram, flaresolverr)
        finally:
            if isinstance(flaresolverr, FaceitScoreboardClient):
                try:
                    flaresolverr.close()
                except Exception as exc:
                    LOGGER.warning(
                        "Could not close the FACEIT scoreboard transports (%s).",
                        type(exc).__name__,
                    )


def _run_once(
    config: Config,
    faceit: FaceitClient,
    telegram: TelegramClient,
    flaresolverr: RatingProvider | None = None,
) -> int:
    state, is_new_state_file = load_state(config.state_file)
    pending = state.get(PENDING_MESSAGES_KEY, {})
    previous_pending_ids = list(pending)
    queues: dict[str, list[str]] = {}
    match_times: dict[str, float] = {}
    sent_matches = set(state.get(SENT_MATCHES_KEY, []))
    # These messages are already delivered even when optional ratings are pending.
    sent_matches.update(pending)
    if sent_matches != set(state.get(SENT_MATCHES_KEY, [])):
        state[SENT_MATCHES_KEY] = sorted(sent_matches)
        save_state(config.state_file, state)
    had_error = False
    baseline_count = 0
    for player_id, nickname in config.players.items():
        if player_id not in state:
            latest = faceit.latest_match(player_id, config.game_id)
            if not latest.ok:
                had_error = True
                continue
            if not config.notify_on_first_run:
                state[player_id] = latest.match_id or ""
                baseline_count += 1
                continue
            matches = [(latest.match_id, 0.0)] if latest.match_id else []
        else:
            history = faceit.matches_since(player_id, config.game_id, state[player_id])
            if not history.ok:
                LOGGER.warning("Could not read all new matches for %s; cursor preserved.", nickname)
                had_error = True
                continue
            matches = list(history.matches)
        queues[player_id] = [mid for mid, _ in matches]
        for mid, finished in matches:
            match_times[mid] = finished

    if baseline_count:
        LOGGER.info("Created a baseline for %s new player(s); no old match was sent.", baseline_count)
    if had_error:
        # Without complete history, global chronological order cannot be known.
        if baseline_count:
            save_state(config.state_file, state)
        return 1

    pending_match_ids = sorted(match_times, key=lambda mid: (match_times[mid], mid))
    new_match_count = sum(mid not in sent_matches for mid in pending_match_ids)
    if new_match_count:
        LOGGER.info("Found %s pending match(es).", new_match_count)
    else:
        LOGGER.info("No new matches found.")

    def advance_cursors(match_id: str) -> bool:
        advanced = False
        for pid, queue in queues.items():
            if queue and queue[0] == match_id:
                queue.pop(0)
                state[pid] = match_id
                advanced = True
        return advanced

    for match_id in pending_match_ids:
        if match_id in sent_matches:
            if advance_cursors(match_id):
                save_state(config.state_file, state)
            continue
        match_details = faceit.match_details(match_id)
        if match_details is None:
            had_error = True
            break

        stats_data = faceit.match_stats(match_id)
        if stats_data is None:
            fallback = getattr(flaresolverr, "match_stats", None)
            if callable(fallback):
                try:
                    stats_data = fallback(match_id, config.game_id, match_details)
                except Exception as exc:
                    LOGGER.warning("Fallback statistics failed for match %s (%s).",
                                   match_id, type(exc).__name__)
            if stats_data is None:
                LOGGER.warning("Statistics unavailable from both sources for match %s; queue paused.", match_id)
                had_error = True
                break
            LOGGER.info("Using scoreboard fallback statistics for match %s.", match_id)

        checked_at = time.time()
        faceit_ratings = ratings_for_match(flaresolverr, match_id, config.game_id)
        match_players = tracked_match_players(stats_data, config.players)
        waiting = flaresolverr is not None and any(
            pid not in faceit_ratings for pid in match_players
        )

        message = build_message(
            match_id,
            match_details,
            stats_data,
            config.players,
            config.game_id,
            config.timezone,
            faceit_ratings,
            RATING_WAITING if waiting else None,
        )
        if message is None:
            had_error = True
            break

        message_id = telegram.send_message(message)
        if not message_id:
            had_error = True
            break

        if waiting:
            pending[match_id] = {
                "message_id": message_id, "chat_id": config.telegram_chat_id,
                "sent_at": time.time(), "game_id": config.game_id,
                "last_rating_check": checked_at,
                "timezone": config.timezone_name, "details": match_details,
                "stats": stats_data, "players": match_players, "last_text": message,
                "ratings": {
                    pid: {"rating": rating.rating, "swing": rating.swing}
                    for pid, rating in faceit_ratings.items() if pid in match_players
                },
            }
            state[PENDING_MESSAGES_KEY] = pending
        sent_matches.add(match_id)
        state[SENT_MATCHES_KEY] = sorted(sent_matches)
        advance_cursors(match_id)
        # Persist each successful send together with its update job.
        save_state(config.state_file, state)
        LOGGER.info("Sent a notification for match %s.", match_id)

    if is_new_state_file or baseline_count:
        save_state(config.state_file, state)
    if not update_pending_messages(
        config, state, previous_pending_ids, telegram, flaresolverr
    ):
        had_error = True

    return 1 if had_error else 0


def build_argument_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Send Telegram notifications for completed FACEIT matches."
    )
    parser.add_argument(
        "--check-config",
        action="store_true",
        help="validate environment variables without making network requests",
    )
    parser.add_argument(
        "--test-telegram",
        action="store_true",
        help="send one test message and exit",
    )
    parser.add_argument(
        "--ratings-only", action="store_true",
        help="update queued messages without checking player history",
    )
    parser.add_argument("--version", action="version", version=VERSION)
    return parser


class TelegramTokenFilter(logging.Filter):
    """Redact Bot API credentials from third-party retry warnings as well."""

    def filter(self, record: logging.LogRecord) -> bool:
        record.msg = re.sub(r"/bot\d+:[A-Za-z0-9_-]+", "/bot<redacted>", record.getMessage())
        record.args = ()
        return True


def configure_logging(level: str = "INFO") -> None:
    logging.basicConfig(
        level=getattr(logging, level, logging.INFO),
        format="%(asctime)s %(levelname)s %(message)s",
    )
    for handler in logging.getLogger().handlers:
        if not any(isinstance(item, TelegramTokenFilter) for item in handler.filters):
            handler.addFilter(TelegramTokenFilter())


def main(argv: list[str] | None = None) -> int:
    args = build_argument_parser().parse_args(argv)
    configure_logging()

    try:
        config = Config.from_env()
    except ConfigurationError as exc:
        LOGGER.error("Configuration error: %s", exc)
        return 2

    logging.getLogger().setLevel(getattr(logging, config.log_level))

    if args.check_config:
        LOGGER.info(
            "Configuration is valid: %s player(s), game=%s, timezone=%s, "
            "state=%s, curl_cffi=%s, flaresolverr=%s, telegram_proxy=%s.",
            len(config.players),
            config.game_id,
            config.timezone_name,
            config.state_file,
            "enabled" if config.curl_cffi_enabled else "disabled",
            "enabled" if config.flaresolverr_enabled else "disabled",
            "enabled" if config.telegram_proxy_url else "disabled",
        )
        return 0

    session = build_http_session()
    try:
        telegram = TelegramClient(
            session,
            config.telegram_bot_token,
            config.telegram_chat_id,
            config.request_timeout,
            config.telegram_proxy_url,
        )

        if args.test_telegram:
            if telegram.send_message("✅ FACEIT Match Bot: тестовое сообщение."):
                LOGGER.info("Telegram test message sent successfully.")
                return 0
            return 1

        faceit = FaceitClient(
            session, config.faceit_api_key, config.request_timeout
        )
        scoreboard = build_scoreboard_client(config, session)
        return run_once(config, faceit, telegram, scoreboard, ratings_only=args.ratings_only)
    except StateError as exc:
        LOGGER.error("State error: %s", exc)
        return 2
    finally:
        session.close()


if __name__ == "__main__":
    sys.exit(main())
