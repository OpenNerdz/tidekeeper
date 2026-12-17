from datetime import datetime
import unittest
from types import SimpleNamespace
from unittest import mock

from tidal_dl.http import retry_after_seconds
from tidal_dl.settings import SETTINGS
from tidal_dl.tidal import (
    API_BASE_PRIMARY,
    PLAYBACK_ASSET_NOT_READY_ATTEMPTS,
    RateLimitWaitBudget,
    RequestRateLimiter,
    TidalAPI,
    TidalApiError,
    _pauseText,
)


def _response(status_code, payload=None, text="", headers=None):
    payload = {} if payload is None else payload
    return SimpleNamespace(
        status_code=status_code,
        text=text,
        headers=headers or {},
        close=mock.Mock(),
        json=mock.Mock(return_value=payload),
    )


class RateLimitWaitBudgetTests(unittest.TestCase):
    def test_budget_allows_until_cap_is_reached(self):
        budget = RateLimitWaitBudget(maxWaitSeconds=10)
        self.assertTrue(budget.allows(6))
        budget.record(6)
        self.assertTrue(budget.allows(4))
        self.assertFalse(budget.allows(4.5))
        self.assertEqual(budget.attempts, 1)
        self.assertEqual(budget.waited, 6)


class ManifestAttemptBudgetTests(unittest.TestCase):
    def test_openapi_manifest_asset_not_ready_is_bounded(self):
        api = TidalAPI()
        not_ready = _response(401, {"subStatus": 4005, "userMessage": "Asset is not ready for playback"})
        with mock.patch.object(api.session, "get", return_value=not_ready) as get, \
             mock.patch.object(api, "_waitForStreamRequestQuota"), \
             mock.patch("tidal_dl.tidal.time.sleep") as sleep, \
             mock.patch("builtins.print"):
            with self.assertRaises(TidalApiError) as raised:
                api._getOpenApiTrackManifestOnce(1, ["FLAC"], "DOWNLOAD")
        self.assertEqual(raised.exception.statusCode, 401)
        self.assertEqual(get.call_count, PLAYBACK_ASSET_NOT_READY_ATTEMPTS)
        self.assertEqual(sleep.call_count, PLAYBACK_ASSET_NOT_READY_ATTEMPTS)

    def test_openapi_manifest_429_does_not_consume_asset_attempts(self):
        api = TidalAPI()
        limited = _response(429, text="rate limited", headers={"Retry-After": "1"})
        not_ready = _response(401, {"subStatus": 4005, "userMessage": "Asset is not ready for playback"})
        success = _response(200, {"data": {"attributes": {"manifest": "ok"}}})
        # More 429s than the asset budget, then one asset wait, then success.
        responses = [limited] * (PLAYBACK_ASSET_NOT_READY_ATTEMPTS + 2) + [not_ready, success]
        with mock.patch.object(api.session, "get", side_effect=responses) as get, \
             mock.patch.object(api, "_applyRateLimitPenalty", return_value=1.0), \
             mock.patch.object(api, "_waitForStreamRequestQuota"), \
             mock.patch("tidal_dl.tidal.time.sleep"), \
             mock.patch("builtins.print"):
            result = api._getOpenApiTrackManifestOnce(1, ["FLAC"], "DOWNLOAD")
        self.assertEqual(result, {"manifest": "ok"})
        self.assertEqual(get.call_count, len(responses))


class RateLimitWaitCapTests(unittest.TestCase):
    def test_catalog_429_retries_beyond_three_until_success(self):
        api = TidalAPI()
        limited = SimpleNamespace(
            status_code=429,
            text="rate limited",
            headers={"Retry-After": "1"},
            close=mock.Mock(),
            json=mock.Mock(return_value={}),
        )
        success = SimpleNamespace(
            status_code=200,
            text='{"id":1}',
            headers={},
            close=mock.Mock(),
            json=mock.Mock(return_value={"id": 1}),
        )
        with mock.patch.object(api.session, "get", side_effect=[limited, limited, limited, limited, success]) as get, \
             mock.patch.object(api, "_applyRateLimitPenalty", return_value=1.0), \
             mock.patch("tidal_dl.tidal.time.sleep") as sleep, \
             mock.patch("builtins.print"):
            result = api._getOnce("albums/1", urlpre=API_BASE_PRIMARY)
        self.assertEqual(result, {"id": 1})
        self.assertEqual(get.call_count, 5)
        self.assertEqual(sleep.call_count, 4)

    def test_catalog_429_gives_up_after_wait_cap(self):
        api = TidalAPI()
        limited = SimpleNamespace(
            status_code=429,
            text="rate limited",
            headers={"Retry-After": "60"},
            close=mock.Mock(),
            json=mock.Mock(return_value={}),
        )
        with mock.patch.object(api.session, "get", return_value=limited), \
             mock.patch.object(api, "_applyRateLimitPenalty", return_value=60.0), \
             mock.patch("tidal_dl.tidal.time.sleep") as sleep, \
             mock.patch("builtins.print"):
            with self.assertRaises(TidalApiError) as raised:
                api._getOnce("albums/1", urlpre=API_BASE_PRIMARY)
        self.assertEqual(raised.exception.statusCode, 429)
        # First 429 waits 60s (under 90s cap); second 60s would exceed the cap.
        self.assertEqual(sleep.call_count, 1)

    def test_openapi_manifest_429_retries_beyond_three(self):
        api = TidalAPI()
        limited = SimpleNamespace(
            status_code=429,
            text="rate limited",
            headers={"Retry-After": "1"},
            close=mock.Mock(),
            json=mock.Mock(return_value={}),
        )
        success = SimpleNamespace(
            status_code=200,
            text='{"data":{"attributes":{"manifest":"ok"}}}',
            headers={},
            close=mock.Mock(),
            json=mock.Mock(return_value={"data": {"attributes": {"manifest": "ok"}}}),
        )
        with mock.patch.object(api.session, "get", side_effect=[limited, limited, limited, limited, success]) as get, \
             mock.patch.object(api, "_applyRateLimitPenalty", return_value=1.0), \
             mock.patch.object(api, "_waitForStreamRequestQuota"), \
             mock.patch("tidal_dl.tidal.time.sleep") as sleep, \
             mock.patch("builtins.print"):
            result = api._getOpenApiTrackManifestOnce(1, ["FLAC"], "DOWNLOAD")
        self.assertEqual(result, {"manifest": "ok"})
        self.assertEqual(get.call_count, 5)
        self.assertEqual(sleep.call_count, 4)


class LongRetryAfterTests(unittest.TestCase):
    """A Retry-After beyond the wait budget pauses visibly instead of failing."""

    def setUp(self):
        self.api = TidalAPI()
        self.addCleanup(self.api.session.close)
        self.api.playbackRateLimiter = RequestRateLimiter(minInterval=0.0)
        for name, value in [("downloadDelay", False), ("adaptiveRateLimit", False)]:
            patcher = mock.patch.object(SETTINGS, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

        clock = mock.patch("tidal_dl.tidal.time")
        self.clock = clock.start()
        self.addCleanup(clock.stop)
        self.clock.monotonic.return_value = 100.0

    def test_catalog_request_pauses_for_long_retry_after_then_retries(self):
        limited = _response(429, text="rate limited", headers={"Retry-After": "600"})
        success = _response(200, {"id": 1}, text='{"id":1}')
        with mock.patch.object(self.api.session, "get", side_effect=[limited, success]) as get, \
             mock.patch("tidal_dl.tidal.cancellable_sleep") as sleep, \
             mock.patch("tidal_dl.tidal.print") as printed:
            self.clock.time.side_effect = [1000, 1000, 1599.5, 1600]
            result = self.api._getOnce("albums/1", urlpre=API_BASE_PRIMARY)
        self.assertEqual(result, {"id": 1})
        self.assertEqual(get.call_count, 2)
        self.assertEqual(sleep.call_args_list, [mock.call(1.0), mock.call(0.5)])
        self.assertIn("10 min pause", printed.call_args.args[0])
        self.assertIn(f"Waiting until {datetime.fromtimestamp(1600):%H:%M}", printed.call_args.args[0])

    def test_shared_limiter_counts_suspend_and_honours_longest_pause(self):
        limiter = RequestRateLimiter(minInterval=1.0)
        limiter.holdUntil(4600)
        limiter.holdUntil(2000)
        self.clock.time.side_effect = [1000, 1000, 4500, 4700, 4700]
        with mock.patch("tidal_dl.tidal.cancellable_sleep") as sleep:
            limiter.wait()
        self.assertEqual(sleep.call_args_list, [mock.call(1.0), mock.call(1.0)])

    def test_manifest_request_pauses_for_long_retry_after_then_retries(self):
        limited = _response(429, text="rate limited", headers={"Retry-After": "3600"})
        success = _response(200, {"data": {"attributes": {"manifest": "ok"}}})
        with mock.patch.object(self.api.session, "get", side_effect=[limited, success]), \
             mock.patch.object(self.api, "_waitForStreamRequestQuota"), \
             mock.patch("tidal_dl.tidal.cancellable_sleep") as sleep, \
             mock.patch("tidal_dl.tidal.print"):
            self.clock.time.side_effect = [1000, 1000, 4700, 4700]
            SETTINGS.adaptiveRateLimit = True
            result = self.api._getOpenApiTrackManifestOnce(1, ["FLAC"], "DOWNLOAD")
            self.api.playbackRateLimiter.wait()
        self.assertEqual(result, {"manifest": "ok"})
        sleep.assert_called_once_with(1.0)

    def test_pause_beyond_the_cap_fails_without_waiting(self):
        limited = _response(429, text="rate limited", headers={"Retry-After": str(7 * 60 * 60)})
        with mock.patch.object(self.api.session, "get", return_value=limited) as get, \
             mock.patch("tidal_dl.tidal.cancellable_sleep") as sleep, \
             mock.patch("tidal_dl.tidal.print"):
            with self.assertRaises(TidalApiError) as raised:
                self.api._getOnce("albums/1", urlpre=API_BASE_PRIMARY)
        self.assertEqual(raised.exception.statusCode, 429)
        self.assertEqual(get.call_count, 1)
        sleep.assert_not_called()

    def test_repeated_pauses_stop_at_the_cap(self):
        limited = _response(429, text="rate limited", headers={"Retry-After": str(4 * 60 * 60)})
        with mock.patch.object(self.api.session, "get", return_value=limited) as get, \
             mock.patch("tidal_dl.tidal.cancellable_sleep") as sleep, \
             mock.patch("tidal_dl.tidal.print"):
            self.clock.time.side_effect = [1000, 1000, 15400]
            with self.assertRaises(TidalApiError):
                self.api._getOnce("albums/1", urlpre=API_BASE_PRIMARY)
        self.assertEqual(get.call_count, 2)
        sleep.assert_called_once_with(1.0)

    def test_pause_text(self):
        for seconds, text in [(91, "2 min"), (600, "10 min"), (3600, "1 h"), (5000, "1 h 24 min")]:
            with self.subTest(seconds=seconds):
                self.assertEqual(_pauseText(seconds), text)

    def test_retry_after_seconds_without_a_usable_header(self):
        for headers in [{}, {"Retry-After": "soon"}, {"Retry-After": "-5"}, {"Retry-After": "inf"}]:
            with self.subTest(headers=headers):
                self.assertIsNone(retry_after_seconds(_response(429, headers=headers)))
        self.assertIsNone(retry_after_seconds(None))
        self.assertEqual(retry_after_seconds(_response(429, headers={"Retry-After": "120"})), 120.0)


if __name__ == "__main__":
    unittest.main()
