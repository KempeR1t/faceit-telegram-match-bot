import copy
from dataclasses import replace
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from curl_cffi import requests as curl_requests

from bot import PENDING_MESSAGES_KEY, build_scoreboard_client, run_once
from test_bot import PLAYER_ID, FakeFaceit, FakeHTTPSession, FakeResponse, FakeTelegram, make_config
from test_stats_fallback import MissingStatsFaceit, scoreboard_case, solution


class FakeCurlSession:
    def __init__(self, responses):
        self.responses = responses
        self.requests = []
        self.closed = False

    def get(self, url, **kwargs):
        self.requests.append({"url": url, **kwargs})
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response

    def close(self):
        self.closed = True


class InvalidJSONResponse:
    status_code = 200

    def json(self):
        raise ValueError("Invalid JSON")


def browser_responses(match_id):
    return [
        FakeResponse(200, {"status": "ok", "sessions": []}),
        FakeResponse(200, {"status": "ok", "session": "private"}),
        solution(scoreboard_case(match_id)[1]),
        FakeResponse(200, {"status": "ok"}),
        FakeResponse(200, {"status": "ok", "sessions": []}),
    ]


def web_case(match_id):
    body = scoreboard_case(match_id)[1]
    for team in body["payload"]["cs2"]["teams"]:
        for player in team["players"]:
            player["playerId"] = player.pop("player_id")
            stats = player["stats"]
            stats["faceitRating"] = stats.pop("faceit_rating")
            stats["faceitRatingSwing"] = stats.pop("faceit_rating_swing")
    return body


class CurlScoreboardTests(unittest.TestCase):
    def test_challenge_backoff_shared_across_matches_and_resets_after_success(self):
        challenge = FakeResponse(403, {})
        challenge.headers = {"cf-mitigated": "challenge"}
        html = FakeResponse(200, {})
        html.headers = {"content-type": "text/html; charset=UTF-8"}
        html.text = "<script src='/cdn-cgi/challenge-platform/test'></script>"
        direct = FakeCurlSession([challenge, html] * 4 + [
            challenge, FakeResponse(200, web_case("ok")), challenge, html,
        ])
        with tempfile.TemporaryDirectory() as directory, patch("bot.curl_requests.Session", return_value=direct):
            config = replace(make_config(Path(directory) / "state.json"), flaresolverr_enabled=False)
            for now, delay in [(1000, 600), (1600, 1200), (2800, 1800), (4600, 1800),
                               (6400, 0), (6401, 600)]:
                with patch("bot.time.time", return_value=now), self.assertLogs("faceit_match_bot") as logs:
                    client = build_scoreboard_client(config, FakeHTTPSession([]))
                    result = client.match_ratings("match" if delay else "ok", "cs2")
                    self.assertEqual(bool(result), not delay)
                    self.assertIn("Cloudflare challenge", " ".join(logs.output))
                if delay:
                    before = len(direct.requests)
                    with patch("bot.time.time", return_value=now + delay - 1):
                        other = build_scoreboard_client(config, FakeHTTPSession([]))
                        self.assertEqual(other.match_ratings("other", "cs2"), {})
                        self.assertEqual(len(direct.requests), before)
            self.assertEqual(len(direct.requests), 12)

    def test_skipped_check_does_not_delay_pending_edit(self):
        limited = FakeResponse(429, {})
        limited.headers = {"Retry-After": "900"}
        direct = FakeCurlSession([limited, FakeResponse(200, scoreboard_case("match")[1])])
        with tempfile.TemporaryDirectory() as directory, patch("bot.curl_requests.Session", return_value=direct):
            state = Path(directory) / "state.json"
            state.write_text(json.dumps({PLAYER_ID: "baseline"}))
            config = replace(make_config(state), flaresolverr_enabled=False)
            telegram = FakeTelegram()
            for now in (10000, 10600, 10900):
                with patch("bot.time.time", return_value=now):
                    client = build_scoreboard_client(config, FakeHTTPSession([]))
                    self.assertEqual(run_once(config, FakeFaceit("match"), telegram, client), 0)
                    self.assertEqual(len(telegram.edits), int(now == 10900))
            self.assertEqual(len(telegram.messages), 1)
            self.assertEqual(len(direct.requests), 2)

    def test_bad_rating_falls_back_to_web_with_zero_swing(self):
        bad = scoreboard_case("match")[1]
        bad["payload"]["cs2"]["teams"][0]["players"][0]["stats"]["faceit_rating"] = "bad"
        web = web_case("match")
        web["payload"]["cs2"]["teams"][0]["players"][0]["stats"]["faceitRatingSwing"] = 0
        direct = FakeCurlSession([FakeResponse(200, bad), FakeResponse(200, web)])
        with tempfile.TemporaryDirectory() as directory, patch("bot.curl_requests.Session", return_value=direct):
            config = replace(make_config(Path(directory) / "state.json"), flaresolverr_enabled=False)
            provider = build_scoreboard_client(config, FakeHTTPSession([]))
            self.assertEqual(provider.match_ratings("match", "cs2")[PLAYER_ID].swing, 0)
            self.assertEqual(len(direct.requests), 2)

    def test_rate_limit_survives_restart_and_resumes_with_api(self):
        limited = FakeResponse(429, {})
        limited.headers = {"Retry-After": "900"}
        direct = FakeCurlSession([limited, FakeResponse(200, scoreboard_case("match")[1])])
        with tempfile.TemporaryDirectory() as directory, patch("bot.curl_requests.Session", return_value=direct):
            config = make_config(Path(directory) / "state.json")
            browser = FakeHTTPSession([])
            for now in (1000, 1300, 1899, 1900):
                with patch("bot.time.time", return_value=now):
                    provider = build_scoreboard_client(config, browser)
                    self.assertEqual(bool(provider.match_ratings("match", "cs2")), now == 1900)
            self.assertEqual(len(direct.requests), 2)
            self.assertEqual(browser.requests, [])

    def test_blocked_sources_show_error_then_edit_message(self):
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory) / "state.json"
            state.write_text(json.dumps({PLAYER_ID: "baseline"}))
            config = replace(make_config(state), flaresolverr_enabled=False)
            telegram = FakeTelegram()
            direct = FakeCurlSession([FakeResponse(403, {}), FakeResponse(403, {}),
                                      FakeResponse(200, scoreboard_case("match")[1])])
            with patch("bot.curl_requests.Session", return_value=direct):
                for now in (10000, 10300, 10600):
                    with patch("bot.time.time", return_value=now):
                        provider = build_scoreboard_client(config, FakeHTTPSession([]))
                        self.assertEqual(run_once(config, FakeFaceit("match"), telegram, provider), 0)
                        if now == 10300:
                            self.assertEqual(len(direct.requests), 2)
                            self.assertFalse(telegram.edits)
            self.assertEqual(len(telegram.messages), 1)
            self.assertIn("⏳ Rating и Swing ожидаются", telegram.messages[0])
            self.assertIn("-6.15%", telegram.edits[0][1])

    def test_direct_scoreboard_delivers_missing_stats_and_ratings_in_order(self):
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory) / "state.json"
            state.write_text(json.dumps({PLAYER_ID: "baseline"}))
            browser = FakeHTTPSession([])
            direct = FakeCurlSession([
                FakeResponse(200, scoreboard_case("missing-match")[1]),
                FakeResponse(200, scoreboard_case("next-match")[1]),
            ])
            telegram = FakeTelegram()
            with patch("bot.curl_requests.Session", return_value=direct):
                config = make_config(state)
                provider = build_scoreboard_client(config, browser)
                result = run_once(config, MissingStatsFaceit("unused"), telegram, provider)

            self.assertEqual(result, 0)
            self.assertEqual(len(telegram.messages), 2)
            self.assertIn("missing-match/scoreboard", telegram.messages[0])
            self.assertIn("next-match/scoreboard", telegram.messages[1])
            self.assertIn("12/28", telegram.messages[0])
            self.assertIn("🔻 -6.15%", telegram.messages[0])
            self.assertEqual(json.loads(state.read_text())[PLAYER_ID], "next-match")
            self.assertEqual(len(direct.requests), 2)
            self.assertEqual(browser.requests, [])
            self.assertTrue(direct.closed)
            self.assertTrue(direct.requests[0]["url"].startswith("https://api.faceit.com/"))

    def test_failed_or_invalid_direct_response_falls_back_and_delivers(self):
        cases = [
            [FakeResponse(403, {}), FakeResponse(403, {})],
            [FakeResponse(503, {})],
            [InvalidJSONResponse()],
            [FakeResponse(200, {"errors": [{"code": "err_f0"}]})],
            [FakeResponse(200, scoreboard_case("another-match")[1])],
            [curl_requests.RequestsError("Connection failed")],
        ]
        for responses in cases:
            with self.subTest(response=type(responses[0]).__name__), tempfile.TemporaryDirectory() as directory:
                state = Path(directory) / "state.json"
                state.write_text(json.dumps({PLAYER_ID: "baseline"}))
                browser = FakeHTTPSession(browser_responses("match"))
                direct = FakeCurlSession(responses + [FakeResponse(503, {})])
                telegram = FakeTelegram()
                with patch("bot.curl_requests.Session", return_value=direct), patch("bot.time.sleep"):
                    config = make_config(state)
                    provider = build_scoreboard_client(config, browser)
                    result = run_once(config, FakeFaceit("match"), telegram, provider)

                self.assertEqual(result, 0)
                self.assertEqual(len(telegram.messages), 1)
                self.assertIn("🔻 -6.15%", telegram.messages[0])
                self.assertEqual(json.loads(state.read_text())[PLAYER_ID], "match")
                commands = [request["json"]["cmd"] for request in browser.requests]
                self.assertEqual(commands.count("request.get"), 1)
                self.assertEqual(commands.count("sessions.destroy"), 1)
                self.assertTrue(direct.closed)

    def test_disabled_browser_preserves_cache_and_pauses_missing_stats(self):
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory) / "state.json"
            original = json.dumps({PLAYER_ID: "baseline"})
            state.write_text(original)
            cache_file = state.with_name("faceit_ratings.json")
            cached = json.dumps({"cs2/missing-match": {
                PLAYER_ID: {"rating": 1.8, "swing": 0.05},
            }})
            cache_file.write_text(cached)
            browser = FakeHTTPSession([])
            direct = FakeCurlSession([FakeResponse(403, {}) for _ in range(4)])
            config = replace(make_config(state), flaresolverr_enabled=False)
            telegram = FakeTelegram()
            with patch("bot.curl_requests.Session", return_value=direct), patch("bot.time.sleep"):
                provider = build_scoreboard_client(config, browser)
                ratings = provider.match_ratings("missing-match", "cs2")
                result = run_once(config, MissingStatsFaceit("unused"), telegram, provider)

            self.assertEqual(ratings[PLAYER_ID].rating, 1.8)
            self.assertEqual(result, 1)
            self.assertEqual(telegram.messages, [])
            self.assertEqual(state.read_text(), original)
            self.assertEqual(cache_file.read_text(), cached)
            self.assertEqual(browser.requests, [])

    def test_403_uses_web_json_then_prefers_direct_again(self):
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory) / "state.json"
            state.write_text(json.dumps({PLAYER_ID: "baseline"}))
            browser = FakeHTTPSession([])
            direct = FakeCurlSession([
                FakeResponse(403, {}),
                FakeResponse(200, web_case("missing-match")),
                FakeResponse(200, scoreboard_case("next-match")[1]),
            ])
            config = replace(make_config(state), flaresolverr_enabled=False)
            telegram = FakeTelegram()
            with patch("bot.curl_requests.Session", return_value=direct) as factory, patch("bot.time.sleep") as sleep:
                provider = build_scoreboard_client(config, browser)
                result = run_once(config, MissingStatsFaceit("unused"), telegram, provider)

            self.assertEqual(result, 0)
            self.assertEqual(len(telegram.messages), 2)
            self.assertIn("12/28", telegram.messages[0])
            self.assertIn("🔻 -6.15%", telegram.messages[0])
            self.assertEqual(json.loads(state.read_text())[PLAYER_ID], "next-match")
            self.assertEqual(len(direct.requests), 3)
            self.assertTrue(direct.requests[0]["url"].startswith("https://api.faceit.com/"))
            self.assertTrue(direct.requests[1]["url"].startswith("https://www.faceit.com/api/"))
            self.assertTrue(direct.requests[2]["url"].startswith("https://api.faceit.com/"))
            factory.assert_called_once()
            sleep.assert_not_called()
            self.assertEqual(browser.requests, [])
            self.assertTrue(direct.closed)

    def test_pending_message_receives_ratings_on_a_later_direct_lookup(self):
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory) / "state.json"
            state.write_text(json.dumps({PLAYER_ID: "baseline"}))
            payload = copy.deepcopy(scoreboard_case("match")[1])
            for team in payload["payload"]["cs2"]["teams"]:
                for player in team["players"]:
                    player["stats"].pop("faceit_rating")
                    player["stats"].pop("faceit_rating_swing")
            browser = FakeHTTPSession([])
            telegram = FakeTelegram()
            config = make_config(state)
            for now, response in [(10000, payload), (10600, scoreboard_case("match")[1])]:
                direct = FakeCurlSession([FakeResponse(200, response)])
                with patch("bot.curl_requests.Session", return_value=direct), patch("bot.time.time", return_value=now):
                    provider = build_scoreboard_client(config, browser)
                    self.assertEqual(run_once(config, FakeFaceit("match"), telegram, provider), 0)

            self.assertEqual(len(telegram.messages), 1)
            self.assertIn("ожидаются", telegram.messages[0])
            self.assertEqual(len(telegram.edits), 1)
            self.assertIn("🔻 -6.15%", telegram.edits[0][1])
            self.assertEqual(json.loads(state.read_text())[PENDING_MESSAGES_KEY], {})
            self.assertEqual(browser.requests, [])

    def test_transport_flags_allow_legacy_mode_and_disable_scoreboard(self):
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory) / "state.json"
            config = replace(make_config(state), curl_cffi_enabled=False)
            browser = FakeHTTPSession(browser_responses("match"))
            with patch("bot.curl_requests.Session") as direct_factory:
                provider = build_scoreboard_client(config, browser)
                ratings = provider.match_ratings("match", "cs2")
                provider.close()
                direct_factory.assert_not_called()
            self.assertEqual(ratings[PLAYER_ID].rating, 0.728668)
            disabled = replace(config, flaresolverr_enabled=False)
            self.assertIsNone(build_scoreboard_client(disabled, browser))
