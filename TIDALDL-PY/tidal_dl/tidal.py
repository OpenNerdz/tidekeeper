#!/usr/bin/env python
# -*- encoding: utf-8 -*-
'''
@File    :   tidal.py
@Time    :   2019/02/27
@Author  :   Yaronzz
@VERSION :   3.0
@Contact :   yaronhuang@foxmail.com
@Desc    :   tidal api
'''
import copy
import random
import re
import time
import base64
import json
from .runtime import print, check_cancelled, DownloadCancelled, sleep as cancellable_sleep, report_warning
import logging
import math
from collections import OrderedDict
from datetime import datetime
from threading import Lock, RLock
from urllib.parse import quote, unquote, urlparse

import aigpy
import requests
from urllib3.util.retry import Retry

from . import apiKey as apiKeys
from .enums import (
    SOUND_QUALITIES, AudioQuality, Type, VideoQuality,
    audio_quality_fallbacks, audio_quality_label, playback_quality_priority,
)
from .model import (
    Album,
    Artist,
    LoginKey,
    Lyrics,
    Mix,
    Playlist,
    SearchResult,
    StreamRespond,
    StreamUrl,
    Track,
    Video,
    VideoStreamUrl,
)
from .manifests import MAX_MANIFEST_BYTES, ProtectedManifestError, best_dash_representation, hls_variants
from .http import retry_after_seconds, retry_delay, response_bytes
from .settings import SETTINGS, TOKEN, Settings, syncPlaybackRateLimiter

REQUEST_TIMEOUT = (5, 60)
LOGOUT_TIMEOUT = (3, 10)
API_BASE_PRIMARY = 'https://api.tidal.com/v1/'
API_BASE_LEGACY = 'https://api.tidalhifi.com/v1/'
CATALOG_MAX_ATTEMPTS = 3
PLAYBACK_ASSET_NOT_READY_ATTEMPTS = 6
AUTH_MAX_ATTEMPTS = 3
# HTTP 429 retries never consume the attempt budget above. Instead the total
# time spent waiting on rate limits for one logical request is capped here.
RATE_LIMIT_MAX_WAIT_SECONDS = 90
# A Retry-After longer than that budget is a deliberate pause request from
# TIDAL: honour it visibly instead of failing every remaining track, up to
# this total per logical request (urllib3's own Retry-After cap).
RATE_LIMIT_MAX_PAUSE_SECONDS = 6 * 60 * 60
# Keep short: signed CDN URLs often expire well under 10 minutes.
STREAM_CACHE_TTL_SECONDS = 90
STREAM_CACHE_MAX_ITEMS = 256
PLAYBACK_BLOCK_TTL_SECONDS = 300
SEARCH_PAGE_SIZE = 50
SEARCH_MAX_ITEMS = 200
SEARCH_RESULT_TYPES = (Type.Artist, Type.Album, Type.Track, Type.Playlist, Type.Video)
SEARCH_BUCKETS = {
    Type.Track: 'tracks',
    Type.Video: 'videos',
    Type.Album: 'albums',
    Type.Artist: 'artists',
    Type.Playlist: 'playlists',
}

# OpenAPI trackManifests `previewReason` values, explained in preview errors.
PREVIEW_REASONS = {
    'FULL_REQUIRES_SUBSCRIPTION': 'needs an active TIDAL subscription',
    'FULL_REQUIRES_PURCHASE': 'must be bought on TIDAL',
    'FULL_REQUIRES_HIGHER_ACCESS_TIER': 'needs a higher TIDAL plan',
}
# StreamUrl loudness fields, filled from playback and manifest responses.
REPLAY_GAIN_FIELDS = ('trackReplayGain', 'trackPeakAmplitude', 'albumReplayGain', 'albumPeakAmplitude')


def _waitUntil(deadline):
    """Count time spent suspended even on systems where sleep timers stop."""
    while (remaining := deadline - time.time()) > 0:
        cancellable_sleep(min(remaining, 1.0))


class RequestRateLimiter:
    def __init__(self, minInterval=1.0, jitter=0.5):
        self.minInterval = minInterval
        self.jitter = jitter
        self._adaptiveInterval = 0.0
        self._successes = 0
        self._lock = Lock()
        self._nextAllowed = 0.0
        self._pauseUntil = 0.0

    def effectiveInterval(self):
        return max(self.minInterval, self._adaptiveInterval)

    def penalize(self, retryAfter=None, *, schedule=True):
        with self._lock:
            current = self.effectiveInterval()
            target = float(retryAfter) if retryAfter is not None else max(5.0, current * 2.0)
            self._adaptiveInterval = min(300.0, max(current, target))
            self._successes = 0
            if schedule:
                self._nextAllowed = max(self._nextAllowed, time.monotonic() + self._adaptiveInterval)
            return self._adaptiveInterval

    def holdUntil(self, deadline):
        """Keep other paced requests back until a server-requested pause ends."""
        with self._lock:
            self._pauseUntil = max(self._pauseUntil, deadline)

    def reward(self):
        with self._lock:
            if self._adaptiveInterval <= self.minInterval:
                self._adaptiveInterval = 0.0
                return self.effectiveInterval()
            self._successes += 1
            if self._successes >= 5:
                self._adaptiveInterval = max(self.minInterval, self._adaptiveInterval * 0.8)
                self._successes = 0
            return self.effectiveInterval()

    def wait(self):
        if self.effectiveInterval() <= 0:
            return 0.0

        # Keep ordinary request spacing monotonic. Reserve a slot only after
        # the wall-clock pause ends, in case another worker extends it.
        paused = 0.0
        while True:
            with self._lock:
                deadline = self._pauseUntil
                remaining = deadline - time.time()
                if remaining <= 0:
                    now = time.monotonic()
                    delay = max(0.0, self._nextAllowed - now)
                    base = now + delay
                    self._nextAllowed = base + self.effectiveInterval() + random.uniform(0, self.jitter)
                    break
            paused += remaining
            _waitUntil(deadline)

        if delay > 0:
            cancellable_sleep(delay)
        return paused + delay


PLAYBACK_RATE_LIMITER = RequestRateLimiter()


class RateLimitWaitBudget:
    """Cumulative HTTP 429 back-off allowance for a single logical request.

    Rate-limited responses are retried without consuming the caller's normal
    attempt budget; instead the total time slept is capped so a persistently
    throttled client eventually fails instead of hanging forever.
    """

    def __init__(self, maxWaitSeconds=RATE_LIMIT_MAX_WAIT_SECONDS):
        self.maxWaitSeconds = maxWaitSeconds
        self.waited = 0.0
        self.attempts = 0
        # Long, server-requested pauses are tracked apart from short waits.
        self.paused = 0.0

    def allows(self, delay):
        return math.isfinite(delay) and delay > 0 and self.waited + delay <= self.maxWaitSeconds

    def record(self, delay):
        self.waited += delay
        self.attempts += 1


def _pauseText(seconds):
    minutes = max(1, math.ceil(seconds / 60))
    hours, minutes = divmod(minutes, 60)
    if not hours:
        return f"{minutes} min"
    return f"{hours} h {minutes} min" if minutes else f"{hours} h"


class TidalApiError(Exception):
    def __init__(self, message, statusCode=None, errorCodes=None):
        super().__init__(message)
        self.statusCode = statusCode
        self.errorCodes = errorCodes or []


class TidalPlaybackClientError(TidalApiError):
    """A playback service rejected the client; login validity is unproven."""


class TidalStreamUnavailable(Exception):
    pass


class TidalAPI(object):
    def __init__(self):
        self.key = LoginKey()
        self.apiKey = apiKeys.getItem(apiKeys.getDefaultIndex())
        self.session = requests.Session()
        # Retry transient connection failures at the transport level; HTTP
        # status handling (401/404/429) stays in the request helpers. urllib3
        # would otherwise sleep out a 429/503 Retry-After (up to 6 h) unseen.
        retries = Retry(total=3, respect_retry_after_header=False)
        adapter = requests.adapters.HTTPAdapter(pool_connections=8, pool_maxsize=16, max_retries=retries)
        self.session.mount("http://", adapter)
        self.session.mount("https://", adapter)
        self.playbackRateLimiter = PLAYBACK_RATE_LIMITER
        self._playbackBlockedParams = {}
        self._streamCache = OrderedDict()
        self._streamCacheLock = Lock()
        self._tokenRefreshLock = Lock()
        self._authStateLock = RLock()
        self._sessionGeneration = 0
        self._deviceLoginGeneration = 0
        # Serialize stream-manifest resolution so multi-thread downloads do not
        # stampede playback/OpenAPI endpoints.
        self._streamResolveLock = Lock()
        # Session caches that cut repeat catalog / Atmos-miss traffic.
        self._artistAlbumsCache = {}
        self._atmosAlbumTwinCache = {}
        self._atmosTrackTwinCache = {}
        self._atmosUnavailableTrackIds = set()

    def clearSession(self):
        """Invalidate pending logins and all account/client-dependent caches."""
        with self._authStateLock:
            self._sessionGeneration += 1
            self._deviceLoginGeneration += 1
            self.key = LoginKey()
            self.clearSessionCaches()

    def clearSavedSession(self):
        """Remove a persisted login that cannot be used by the active client."""
        with self._authStateLock:
            self.clearSession()
            TOKEN.userid = None
            TOKEN.countryCode = None
            TOKEN.clientId = None
            TOKEN.accessToken = None
            TOKEN.refreshToken = None
            TOKEN.expiresAfter = 0
            TOKEN.save()

    def logoutSavedSession(self, revoke=None):
        """Clear local state immediately, then revoke the captured session.

        The desktop can supply a dispatcher to run revocation in a worker.
        That worker must never clear local state belonging to a later login.
        """
        access_token = self.key.accessToken or getattr(TOKEN, 'accessToken', None)
        self.clearSavedSession()
        if not access_token:
            return False
        return (revoke or self.revokeSession)(access_token)

    def revokeSession(self, access_token):
        """Best-effort remote revocation without changing current login state."""
        revoked = False
        try:
            if access_token:
                response = self.session.post(
                    'https://api.tidal.com/v1/logout',
                    headers={'authorization': f'Bearer {access_token}'},
                    timeout=LOGOUT_TIMEOUT,
                    allow_redirects=False,
                )
                try:
                    revoked = response.status_code in (200, 204, 401)
                    if not revoked:
                        logging.warning('TIDAL session revocation returned HTTP %s.', response.status_code)
                finally:
                    response.close()
        except requests.RequestException as error:
            logging.warning('Unable to revoke the TIDAL session remotely: %s', type(error).__name__)
        return revoked

    def clearSavedSessionIfClientChanged(self):
        """Discard tokens minted for a different (or unknown legacy) client."""
        if aigpy.string.isNull(getattr(TOKEN, 'accessToken', None)):
            return False
        active_client_id = str(self.apiKey.get('clientId') or '')
        saved_client_id = str(getattr(TOKEN, 'clientId', None) or '')
        if not active_client_id or saved_client_id == active_client_id:
            return False
        self.logoutSavedSession()
        return True

    def keyExpiresAfter(self):
        """Absolute expiry for the token the auth server just issued."""
        return time.time() + int(self.key.expiresIn)

    def saveKeyToToken(self, expiresAfter=None):
        """Persist the active login; every sign-in path writes the same fields."""
        with self._authStateLock:
            TOKEN.userid = self.key.userId
            TOKEN.countryCode = self.key.countryCode
            TOKEN.clientId = self.apiKey.get('clientId')
            TOKEN.accessToken = self.key.accessToken
            TOKEN.refreshToken = self.key.refreshToken
            if expiresAfter is not None:
                TOKEN.expiresAfter = expiresAfter
            TOKEN.save()

    def clearSessionCaches(self):
        with self._streamCacheLock:
            self._streamCache.clear()
        self._playbackBlockedParams.clear()
        self._artistAlbumsCache.clear()
        self._atmosAlbumTwinCache.clear()
        self._atmosTrackTwinCache.clear()
        self._atmosUnavailableTrackIds.clear()

    def _responseBody(self, response):
        try:
            body = response.json()
            return body if isinstance(body, dict) else {}
        except ValueError:
            return {}

    def _isAssetNotReady(self, response):
        if response is None or response.status_code != 401:
            return False
        body = self._responseBody(response)
        sub_status = body.get('subStatus', body.get('sub_status'))
        if sub_status == 4005 or str(sub_status) == '4005':
            return True
        message = str(body.get('userMessage', '')).lower()
        return 'not ready for playback' in message or 'asset is not ready' in message

    def _isPlaybackPath(self, path):
        return 'playbackinfo' in (path or '')

    def _shouldTryLegacyApiHost(self, path, error):
        if self._isPlaybackPath(path) or self._isStaleClientError(error):
            return False
        if isinstance(error, TidalApiError):
            return error.statusCode in (404, 500, 502, 503, 504)
        return True

    def _responseErrorCodes(self, response):
        try:
            data = response.json()
        except ValueError:
            return []

        codes = []
        if isinstance(data, dict):
            errors = data.get('errors')
            if isinstance(errors, list):
                codes += [
                    item.get('code') for item in errors
                    if isinstance(item, dict) and item.get('code')
                ]
            if data.get('code'):
                codes.append(data.get('code'))
            for key in ('sub_status', 'subStatus'):
                if data.get(key):
                    codes.append(str(data.get(key)))
        return codes

    def _responseText(self, response):
        text = getattr(response, 'text', None)
        if text:
            return str(text)
        content = getattr(response, 'content', b'') or b''
        if isinstance(content, bytes):
            return content.decode('utf-8', 'replace')
        return str(content)

    def _httpError(self, action, response):
        detail = self._responseText(response)[:200].replace("\n", " ")
        return TidalApiError(
            f"{action} failed: HTTP {response.status_code} {detail}",
            response.status_code,
            self._responseErrorCodes(response),
        )

    def _refreshSavedAccessToken(self, expectedGeneration=None):
        with self._authStateLock:
            generation = self._sessionGeneration
            if expectedGeneration is not None and expectedGeneration != generation:
                return False
            access_token_before_wait = self.key.accessToken
            if TOKEN.accessToken != access_token_before_wait:
                # A manual login may be installed before its caller persists it.
                # An older saved token must never be mistaken for a renewal.
                return False
        with self._tokenRefreshLock:
            with self._authStateLock:
                if generation != self._sessionGeneration:
                    return False
                refresh_token = getattr(TOKEN, 'refreshToken', None)
                if aigpy.string.isNull(refresh_token):
                    return False
                # Another worker may have refreshed while this request waited.
                if (
                    not aigpy.string.isNull(getattr(TOKEN, 'accessToken', None))
                    and TOKEN.accessToken != access_token_before_wait
                ):
                    return TOKEN.accessToken == self.key.accessToken

            try:
                if not self.refreshAccessToken(refresh_token, expectedGeneration=generation):
                    return False
                with self._authStateLock:
                    if generation != self._sessionGeneration:
                        return False
                    self.saveKeyToToken(self.keyExpiresAfter())
                    return True
            except (KeyError, TypeError, ValueError, OSError, requests.RequestException) as error:
                logging.info("Unable to refresh saved access token: %s", error)
                return False

    def _requestIntervalSeconds(self):
        if SETTINGS.downloadDelay is False:
            return 0.0
        return max(0.0, float(SETTINGS.requestIntervalSeconds or 0.0))

    def _waitForStreamRequestQuota(self):
        if SETTINGS.downloadDelay is False:
            return
        syncPlaybackRateLimiter()
        self.playbackRateLimiter.wait()

    def _waitForCatalogRequestQuota(self):
        """Pace catalog calls only while adaptive backoff is elevated after 429s.

        Normal search stays snappy; after rate limits, catalog traffic cools down
        with the same shared limiter used for playback/manifest requests.
        """
        if SETTINGS.downloadDelay is False:
            return
        if not SETTINGS.adaptiveRateLimit:
            return
        syncPlaybackRateLimiter()
        limiter = self.playbackRateLimiter
        if limiter.effectiveInterval() <= max(limiter.minInterval, 0.0):
            return
        limiter.wait()

    def _applyRateLimitPenalty(self, response, attempt):
        delay = self._retryAfter(response, attempt)
        if SETTINGS.adaptiveRateLimit:
            penalize = getattr(self.playbackRateLimiter, 'penalize', None)
            if penalize is not None:
                delay = penalize(delay)
        return delay

    def _backOffForRateLimit(self, action, response, budget):
        """Sleep after an HTTP 429, or raise once the cumulative wait cap is reached.

        Shared by the catalog and OpenAPI manifest request loops so both apply
        the same adaptive penalty, logging, and wait-cap semantics.
        """
        requested = retry_after_seconds(response)
        if requested is not None and requested > budget.maxWaitSeconds:
            self._pauseForRateLimit(action, response, budget, requested)
            return
        delay = self._applyRateLimitPenalty(response, budget.attempts)
        if not budget.allows(delay):
            raise self._httpError(action, response)
        print(f"Too many requests, automatically waiting {delay:g} seconds before retry.")
        response.close()
        cancellable_sleep(delay)
        budget.record(delay)

    def _pauseForRateLimit(self, action, response, budget, seconds):
        """Honour a long Retry-After, telling the user when requests resume.

        Failing instead would fail every following track too, since TIDAL
        answers each of them the same way until the pause is over.
        """
        if budget.paused + seconds > RATE_LIMIT_MAX_PAUSE_SECONDS:
            raise self._httpError(action, response)
        if SETTINGS.adaptiveRateLimit:
            # The pause itself satisfies TIDAL; only ease back in afterwards.
            penalize = getattr(self.playbackRateLimiter, 'penalize', None)
            if penalize is not None:
                penalize(schedule=False)
        deadline = time.time() + seconds
        holdUntil = getattr(self.playbackRateLimiter, 'holdUntil', None)
        if holdUntil is not None:
            holdUntil(deadline)
        resume = datetime.fromtimestamp(deadline)
        print(f"Too many requests: TIDAL asked for a {_pauseText(seconds)} pause. "
              f"Waiting until {resume:%H:%M}; cancel to stop.")
        response.close()
        _waitUntil(deadline)
        budget.paused += seconds

    def _backOffForAssetNotReady(self, response, attempt):
        """Sleep with a linear, capped delay while TIDAL finishes preparing an asset."""
        delay = min(5 * (attempt + 1), 30)
        print(f"Asset not ready for playback, waiting {delay:g} seconds before retry.")
        response.close()
        cancellable_sleep(delay)

    def _rewardStreamRequest(self):
        if not SETTINGS.adaptiveRateLimit:
            return
        reward = getattr(self.playbackRateLimiter, 'reward', None)
        if reward is not None:
            reward()

    def _isPlaybackBlockedError(self, error):
        if not isinstance(error, TidalApiError):
            return False
        # Generic 403/404 responses can be track- or endpoint-specific. Only an
        # explicit client capability error is safe to cache across tracks.
        return 'CLIENT_NOT_ENTITLED' in error.errorCodes

    def _isNonRetryableTidalApiError(self, error, playbackRequest=False):
        if not isinstance(error, TidalApiError):
            return False
        if error.statusCode == 429:
            # A 429 reaches this handler only after its wait budget is spent.
            return True
        if self._isPlaybackBlockedError(error):
            return True
        if playbackRequest and error.statusCode == 401:
            return True
        return error.statusCode in (400, 403, 404, 405, 406, 410, 422)

    def _isStaleClientError(self, error):
        if isinstance(error, TidalApiError) and any(str(code) == '4022' for code in error.errorCodes):
            return True
        text = str(error or "").lower()
        return 'client referenced in the request' in text or 'substatus 4022' in text

    def _isStaleClientResponse(self, response):
        if response is None or response.status_code != 404:
            return False
        body = self._responseBody(response)
        if any(str(code) == '4022' for code in self._responseErrorCodes(response)):
            return True
        return 'client referenced in the request' in str(body.get('userMessage', '')).lower()

    def _playbackClientError(self, endpoint, quality):
        # Do not include response bodies, bearer tokens, or OAuth secrets in
        # diagnostics. A playback-only 4022 does not prove the login is stale.
        client = self.apiKey.get('platform') or 'unknown'
        country = self.key.countryCode or 'unknown'
        return TidalPlaybackClientError(
            f"Playback client rejected (HTTP 404, subStatus 4022; endpoint={endpoint}; "
            f"client={client}; country={country}; quality={quality}). "
            "Your saved login has been kept. This client, account, or requested quality "
            "may be unavailable for playback; try HiFi or configure a quality-priority order. "
            "If it persists, include these diagnostics in an issue report.",
            404,
            ['4022'],
        )

    def _markPlaybackParamBlocked(self, audio_param, error):
        if not audio_param or not isinstance(error, TidalApiError):
            return
        if self._isStaleClientError(error):
            # A 4022 does not prove this quality is unavailable for every track.
            # Keep later downloads from inheriting a playback-specific failure.
            return
        # Only cache client-level capability blocks. A track-specific 403
        # (for example PREREQUISITE_MISSING) must not disable the playback
        # API for every other track in this session.
        if 'CLIENT_NOT_ENTITLED' in error.errorCodes:
            self._playbackBlockedParams[audio_param] = time.monotonic() + PLAYBACK_BLOCK_TTL_SECONDS

    def _isPlaybackParamBlocked(self, audio_param):
        expires = self._playbackBlockedParams.get(audio_param, 0)
        if expires > time.monotonic():
            return True
        self._playbackBlockedParams.pop(audio_param, None)
        return False

    def _isRateLimitError(self, error):
        if isinstance(error, TidalApiError) and error.statusCode is not None:
            return error.statusCode == 429
        text = str(error or "").lower()
        return any(token in text for token in ("429", "too many requests", "rate limit"))

    def _shouldSkipOpenApiFallback(self, error):
        return self._isRateLimitError(error) or (
            self._isStaleClientError(error) and not isinstance(error, TidalPlaybackClientError)
        )

    def _retryAfter(self, response, attempt):
        return retry_delay(response, default=min(5 * (attempt + 1), 30), cap=300,
                           minimum=max(1.0, self._requestIntervalSeconds()))

    def _get(self, path, params=None, urlpre=None):
        if urlpre is not None:
            return self._getOnce(path, params, urlpre)
        try:
            return self._getOnce(path, params, API_BASE_PRIMARY)
        except DownloadCancelled:
            raise
        except Exception as e:
            if self._shouldTryLegacyApiHost(path, e):
                return self._getOnce(path, params, API_BASE_LEGACY)
            raise

    def _getOnce(self, path, params=None, urlpre=API_BASE_PRIMARY):
        params = {} if params is None else dict(params)
        detail = None
        respond = None
        lastError = None
        refreshedToken = False
        url = urlpre + path
        playbackRequest = self._isPlaybackPath(path)
        maxAttempts = PLAYBACK_ASSET_NOT_READY_ATTEMPTS if playbackRequest else CATALOG_MAX_ATTEMPTS
        index = 0
        rateLimitBudget = RateLimitWaitBudget()
        while index < maxAttempts:
            consumeAttempt = True
            respond = None
            check_cancelled()
            try:
                if playbackRequest:
                    self._waitForStreamRequestQuota()
                else:
                    # Only engages after a 429 raised the adaptive interval.
                    self._waitForCatalogRequestQuota()

                with self._authStateLock:
                    request_generation = self._sessionGeneration
                    header = {'authorization': f'Bearer {self.key.accessToken}'}
                    params['countryCode'] = self.key.countryCode
                respond = self.session.get(url, headers=header, params=params, timeout=REQUEST_TIMEOUT,
                                           allow_redirects=False)

                if respond.status_code == 401 or self._isStaleClientResponse(respond):
                    with self._authStateLock:
                        if request_generation != self._sessionGeneration:
                            raise TidalApiError(
                                "Get operation failed for an earlier login. "
                                "The current login was kept; retry the operation.",
                                respond.status_code,
                                self._responseErrorCodes(respond),
                            )

                if respond.status_code == 429:
                    # Always apply adaptive penalty (catalog and playback) so one
                    # storm cools the whole client, not only stream endpoints.
                    self._backOffForRateLimit("Get operation", respond, rateLimitBudget)
                    consumeAttempt = False
                    continue

                if respond.status_code == 401 and self._isAssetNotReady(respond):
                    self._backOffForAssetNotReady(respond, index)
                    continue

                if (respond.status_code == 401 and not refreshedToken
                        and self._refreshSavedAccessToken(expectedGeneration=request_generation)):
                    refreshedToken = True
                    continue

                if respond.status_code == 404 and self._isStaleClientResponse(respond):
                    if playbackRequest:
                        raise self._playbackClientError(
                            path, params.get('audioquality') or params.get('videoquality') or 'unknown',
                        )
                    if not refreshedToken and self._refreshSavedAccessToken(expectedGeneration=request_generation):
                        refreshedToken = True
                        continue
                    error = self._httpError("Get operation", respond)
                    with self._authStateLock:
                        if request_generation != self._sessionGeneration:
                            raise TidalApiError(
                                "Get operation failed for an earlier login (HTTP 404, subStatus 4022). "
                                "The current login was kept; retry the operation.",
                                404,
                                error.errorCodes,
                            )
                        self.clearSavedSession()
                    raise TidalApiError(
                        "Get operation failed: the saved login session references an API client "
                        "that no longer exists (HTTP 404, subStatus 4022). "
                        "The unusable session was cleared; please log in again.",
                        404,
                        error.errorCodes,
                    )

                if respond.status_code != 200:
                    raise self._httpError("Get operation", respond)

                try:
                    result = json.loads(respond.text)
                except (TypeError, ValueError) as error:
                    raise TidalApiError(
                        "Get operation failed: TIDAL returned invalid JSON.",
                        respond.status_code,
                    ) from error
                if not isinstance(result, dict):
                    raise TidalApiError(
                        "Get operation failed: TIDAL returned an invalid JSON payload.",
                        respond.status_code,
                    )
                if 'status' not in result:
                    if playbackRequest:
                        self._rewardStreamRequest()
                    return result

                if result.get('userMessage') is not None:
                    detail = str(result['userMessage'])
                break
            except TidalApiError as e:
                if self._isNonRetryableTidalApiError(e, playbackRequest) or index >= maxAttempts - 1:
                    raise e
                lastError = e
                if e.statusCode in (500, 502, 503, 504):
                    cancellable_sleep(self._retryAfter(respond, index))
            except DownloadCancelled:
                raise
            except Exception as e:
                lastError = e
            finally:
                if respond is not None:
                    respond.close()
                if consumeAttempt:
                    index += 1

        if respond is not None and self._isAssetNotReady(respond):
            body = self._responseBody(respond)
            message = body.get('userMessage') or 'Asset is not ready for playback'
            raise Exception(f"Get operation failed: {message}") from lastError
        raise Exception(f"Get operation failed: {detail or lastError or 'unexpected response from TIDAL'}") from lastError

    def _getPlaybackData(self, item_id, params, media='tracks'):
        params = dict(params or {})
        params['prefetch'] = 'false'
        endpoints = [
            (API_BASE_PRIMARY, f'{media}/{item_id}/playbackinfopostpaywall/v4'),
            (API_BASE_PRIMARY, f'{media}/{item_id}/playbackinfopostpaywall'),
            (API_BASE_LEGACY, f'{media}/{item_id}/playbackinfopostpaywall/v4'),
            (API_BASE_LEGACY, f'{media}/{item_id}/playbackinfopostpaywall'),
        ]
        last_error = None
        for base, path in endpoints:
            try:
                return self._getOnce(path, params, base)
            except DownloadCancelled:
                raise
            except Exception as e:
                last_error = e
                logging.debug("Playback request failed for %s%s: %s", base, path, e)
                # A v4 404 must fall through to the unversioned and legacy
                # endpoints. Stop only for account/client, auth, or rate-limit
                # failures that cannot be repaired by changing the route.
                if (self._isPlaybackBlockedError(e)
                        or self._isRateLimitError(e)
                        or self._isStaleClientError(e)
                        or (isinstance(e, TidalApiError) and e.statusCode == 401)):
                    break
        raise last_error

    def _getItems(self, path, params=None):
        params = {} if params is None else dict(params)
        params['limit'] = 50
        params['offset'] = 0
        total = 0
        ret = []
        while True:
            data = self._get(path, params)
            if 'totalNumberOfItems' in data:
                total = data['totalNumberOfItems']
            ret += data["items"]
            num = len(data["items"])
            if num < 50 or (total > 0 and len(ret) >= total):
                break
            params['offset'] += num
        return ret

    def _getResolutionList(self, url):
        # Use the media transport for manifest URLs too: it checks every
        # redirect and carries no catalog authorization header.
        from .download import _httpRequest
        response = _httpRequest('GET', url, allow_redirects=True, stream=True)
        try:
            ret = []
            content = response_bytes(response, MAX_MANIFEST_BYTES, 'HLS manifest')
            for width, height, codec, location in hls_variants(content, response.url or url):
                stream = VideoStreamUrl()
                stream.codec = codec
                stream.m3u8Url = location
                stream.resolution = f'{width}x{height}'
                stream.resolutions = [str(width), str(height)]
                ret.append(stream)
            if not ret:
                raise TidalStreamUnavailable('No video variants found in the HLS manifest.')
            return ret
        finally:
            response.close()

    def _post(self, path, data, auth=None, urlpre='https://auth.tidal.com/v1/oauth2'):
        url = urlpre + path
        lastAttempt = AUTH_MAX_ATTEMPTS - 1
        for attempt in range(AUTH_MAX_ATTEMPTS):
            check_cancelled()
            response = None
            try:
                response = self.session.post(url, data=data, auth=auth, timeout=REQUEST_TIMEOUT,
                                             allow_redirects=False)
                if 300 <= response.status_code < 400:
                    raise TidalApiError('Auth endpoint returned an unexpected redirect.', response.status_code)
                try:
                    result = response.json()
                except ValueError as error:
                    detail = self._responseText(response)[:200].replace("\n", " ")
                    if response.status_code < 500:
                        raise TidalApiError(
                            f"Auth operation failed: HTTP {response.status_code} {detail}",
                            response.status_code,
                        ) from error
                    raise requests.HTTPError(
                        f"Unexpected HTTP {response.status_code} response from Tidal auth endpoint: {detail}",
                        response=response,
                    ) from error

                if not isinstance(result, dict):
                    raise TidalApiError("Auth endpoint returned an invalid JSON payload.", response.status_code)
                if response.status_code == 429 or response.status_code >= 500:
                    if attempt == lastAttempt:
                        raise self._httpError("Auth operation", response)
                    delay = self._retryAfter(response, attempt)
                    response.close()
                    cancellable_sleep(delay)
                    continue
                # OAuth errors are valid JSON responses and callers interpret
                # authorization_pending and invalid_grant themselves.
                return result
            except TidalApiError:
                raise
            except requests.RequestException:
                if attempt == lastAttempt:
                    raise
                cancellable_sleep(min(2 ** attempt, 10))
            finally:
                if response is not None:
                    response.close()
        raise TidalApiError("Auth operation failed after retries.")

    def _oauthData(self, **fields):
        """OAuth form body for the active client, with its secret when it has one."""
        data = {'client_id': self.apiKey['clientId'], **fields, 'scope': 'r_usr w_usr w_sub'}
        if not aigpy.string.isNull(self.apiKey.get('clientSecret')):
            data['client_secret'] = self.apiKey['clientSecret']
        return data

    def cancelDeviceLogin(self):
        """Cancel only the pending device grant, leaving saved-session work valid."""
        with self._authStateLock:
            self._deviceLoginGeneration += 1
            self.key.deviceCode = None
            self.key.userCode = None

    def getDeviceCode(self) -> str:
        with self._authStateLock:
            self.cancelDeviceLogin()
            generation = self._deviceLoginGeneration
        result = self._post('/device_authorization', self._oauthData())
        if 'status' in result and result['status'] != 200:
            raise Exception("Device authorization failed. Please choose another apikey.")

        uri = str(result['verificationUri'])
        if '://' not in uri:
            uri = 'https://' + uri
        parsed = urlparse(uri)
        if (parsed.scheme != 'https' or parsed.hostname not in ('link.tidal.com', 'login.tidal.com')
                or parsed.username is not None or parsed.password is not None
                or parsed.port not in (None, 443)):
            raise TidalApiError('Device authorization returned an invalid sign-in address.')
        with self._authStateLock:
            if generation != self._deviceLoginGeneration:
                raise TidalApiError('Login cancelled.')
            self.key.deviceCode = result['deviceCode']
            self.key.userCode = result['userCode']
            self.key.verificationUrl = uri.rstrip('/')
            self.key.authCheckTimeout = max(1, min(3600, int(result['expiresIn'])))
            self.key.authCheckInterval = max(1, min(60, int(result.get('interval') or 5)))
            return self.key.verificationUrl + '/' + quote(str(self.key.userCode), safe='')

    def checkAuthStatus(self) -> bool:
        with self._authStateLock:
            generation = self._deviceLoginGeneration
            device_code = self.key.deviceCode
        result = self._post('/token', self._oauthData(
            device_code=device_code,
            grant_type='urn:ietf:params:oauth:grant-type:device_code',
        ))
        with self._authStateLock:
            if generation != self._deviceLoginGeneration:
                return False
        error = result.get('error')
        if error in ('authorization_pending', 'slow_down'):
            if error == 'slow_down':
                with self._authStateLock:
                    if generation == self._deviceLoginGeneration:
                        self.key.authCheckInterval = min(300, int(self.key.authCheckInterval or 5) + 5)
            return False
        if error in ('expired_token', 'access_denied'):
            raise Exception("Login code expired. Start login again.")
        if 'status' in result and result['status'] != 200:
            if result['status'] == 400 and result.get('sub_status') == 1002:
                return False
            raise Exception("Error while checking for authorization. Trying again...")

        # if auth is successful:
        with self._authStateLock:
            if generation != self._deviceLoginGeneration:
                return False
            self._sessionGeneration += 1
            self.clearSessionCaches()
            self.key.userId = result['user']['userId']
            self.key.countryCode = result['user']['countryCode']
            self.key.accessToken = result['access_token']
            self.key.refreshToken = result['refresh_token']
            self.key.expiresIn = result['expires_in']
        return True

    def verifyAccessToken(self, accessToken) -> bool:
        header = {'authorization': f'Bearer {accessToken}'}
        response = None
        try:
            response = self.session.get('https://api.tidal.com/v1/sessions', headers=header, timeout=REQUEST_TIMEOUT,
                                        allow_redirects=False)
            if response.status_code in (401, 403):
                return False
            if response.status_code != 200:
                raise self._httpError('Session verification', response)
            result = response.json()
            return (isinstance(result, dict) and result.get('status', 200) == 200
                    and result.get('userId') is not None and bool(result.get('countryCode')))
        except ValueError as error:
            raise TidalApiError('Session verification returned invalid JSON.') from error
        finally:
            if response is not None:
                response.close()

    def refreshAccessToken(self, refreshToken, expectedGeneration=None) -> bool:
        with self._authStateLock:
            generation = self._sessionGeneration
            if expectedGeneration is not None and expectedGeneration != generation:
                return False
        result = self._post('/token', self._oauthData(
            refresh_token=refreshToken,
            grant_type='refresh_token',
        ))
        if result.get('error') or ('status' in result and result['status'] != 200):
            return False

        # if auth is successful:
        with self._authStateLock:
            if generation != self._sessionGeneration:
                return False
            self.key.userId = result['user']['userId']
            self.key.countryCode = result['user']['countryCode']
            self.key.accessToken = result['access_token']
            self.key.refreshToken = result.get('refresh_token', refreshToken)
            self.key.expiresIn = result['expires_in']
        return True

    def loginByAccessToken(self, accessToken, userid=None):
        generation = self._sessionGeneration
        header = {'authorization': f'Bearer {accessToken}'}
        response = self.session.get('https://api.tidal.com/v1/sessions', headers=header, timeout=REQUEST_TIMEOUT,
                                    allow_redirects=False)
        try:
            if response.status_code != 200:
                raise self._httpError('Login', response)
            result = response.json()
        except ValueError:
            raise Exception(f"Login failed: unexpected HTTP {response.status_code} response from TIDAL.")
        finally:
            response.close()
        if 'status' in result and result['status'] != 200:
            raise Exception("Login failed!")

        if not aigpy.string.isNull(userid):
            if str(result['userId']) != str(userid):
                raise Exception("User mismatch: the access token belongs to a different account.")

        with self._authStateLock:
            if generation != self._sessionGeneration:
                raise TidalApiError('Login cancelled.')
            self._sessionGeneration += 1
            self.cancelDeviceLogin()
            self.clearSessionCaches()
            self.key = LoginKey()
            self.key.userId = result['userId']
            self.key.countryCode = result['countryCode']
            self.key.accessToken = accessToken

    def getAlbum(self, id) -> Album:
        return aigpy.model.dictToModel(self._get('albums/' + str(id)), Album())

    def getPlaylist(self, id) -> Playlist:
        return aigpy.model.dictToModel(self._get('playlists/' + str(id)), Playlist())

    def getArtist(self, id) -> Artist:
        return aigpy.model.dictToModel(self._get('artists/' + str(id)), Artist())

    def getTrack(self, id) -> Track:
        return aigpy.model.dictToModel(self._get('tracks/' + str(id)), Track())

    def getVideo(self, id) -> Video:
        return aigpy.model.dictToModel(self._get('videos/' + str(id)), Video())

    def getMix(self, id) -> Mix:
        mix = Mix()
        mix.id = id
        mix.tracks, mix.videos = self.getItems(id, Type.Mix)
        return mix

    def getTypeData(self, id, type: Type):
        if type == Type.Album:
            return self.getAlbum(id)
        if type == Type.Artist:
            return self.getArtist(id)
        if type == Type.Track:
            return self.getTrack(id)
        if type == Type.Video:
            return self.getVideo(id)
        if type == Type.Playlist:
            return self.getPlaylist(id)
        if type == Type.Mix:
            return self.getMix(id)
        return None

    def search(self, text: str, type: Type, offset: int = 0, limit: int = 10) -> SearchResult:
        typeStr = type.name.upper() + "S"

        if type == Type.Null:
            typeStr = "ARTISTS,ALBUMS,TRACKS,VIDEOS,PLAYLISTS"

        params = {"query": text,
                  "offset": offset,
                  "limit": limit,
                  "types": typeStr}
        return aigpy.model.dictToModel(self._get('search', params=params), SearchResult())

    def _asItemList(self, items):
        if items is None:
            return []
        if isinstance(items, list):
            return items
        return [items]

    def getSearchResultItems(self, result: SearchResult, type: Type):
        if result is None:
            return []
        bucket = SEARCH_BUCKETS.get(type)
        if not bucket:
            return []
        items = getattr(getattr(result, bucket, None), 'items', None)
        return self._asItemList(items)

    def _normalizeSearchName(self, text) -> str:
        return re.sub(r'[^a-z0-9]+', '', (text or '').casefold())

    def findMatchingSearchArtists(self, text, artists=None):
        needle = self._normalizeSearchName(text)
        if len(needle) < 2:
            return []
        matches = []
        for artist in artists or []:
            name = self._normalizeSearchName(getattr(artist, 'name', None))
            if name and name == needle:
                matches.append(artist)
        return matches

    def searchAll(self, text: str, type: Type, offset: int = 0, limit: int = SEARCH_PAGE_SIZE,
                  max_items: int = SEARCH_MAX_ITEMS) -> SearchResult:
        """Page through catalog search instead of stopping at the first 10 hits."""
        kinds = list(SEARCH_RESULT_TYPES) if type == Type.Null else [type]
        merged = None
        page_offset = max(0, int(offset or 0))
        page_size = max(1, int(limit or SEARCH_PAGE_SIZE))
        cap = max(1, int(max_items or SEARCH_MAX_ITEMS))

        while page_offset < cap:
            page_limit = min(page_size, cap - page_offset)
            page = self.search(text, type, offset=page_offset, limit=page_limit)
            if page is None:
                return merged
            if merged is None:
                merged = page
                for kind in kinds:
                    bucket = getattr(merged, SEARCH_BUCKETS.get(kind, ''), None)
                    if bucket is not None:
                        bucket.items = self.getSearchResultItems(merged, kind)
            else:
                for kind in kinds:
                    bucket = getattr(merged, SEARCH_BUCKETS.get(kind, ''), None)
                    if bucket is None:
                        continue
                    bucket.items = self.getSearchResultItems(merged, kind) + self.getSearchResultItems(page, kind)

            more = False
            for kind in kinds:
                items = self.getSearchResultItems(page, kind)
                bucket = getattr(page, SEARCH_BUCKETS.get(kind, ''), None)
                total = int(getattr(bucket, 'totalNumberOfItems', 0) or 0)
                have = page_offset + len(items)
                page_cap = min(total, cap) if total else have
                if items and have < page_cap:
                    more = True
            if not more:
                break
            page_offset += page_limit
        return merged

    def mergeMatchingArtistAlbums(self, text, albums, artists=None, includeEP=True):
        """Prepend an artist's discography when the query is that artist's name.

        Album search ranks by title, so searching 'O.S.T.R.' hides albums such as
        'Masz to jak w Banku' and never returns some catalog variants.
        """
        matches = self.findMatchingSearchArtists(text, artists)
        existing = self._asItemList(albums)
        if not matches:
            return existing

        seen = set()
        merged = []

        def add(album):
            album_id = str(getattr(album, 'id', '') or '')
            if album_id and album_id in seen:
                return
            if album_id:
                seen.add(album_id)
            merged.append(album)

        for artist in matches:
            artist_id = getattr(artist, 'id', None)
            if artist_id is None or str(artist_id).strip() == '':
                continue
            try:
                discog = self.getArtistAlbums(artist_id, includeEP=includeEP) or []
            except DownloadCancelled:
                raise
            except Exception as e:
                logging.info("Unable to load albums for artist %s: %s", artist_id, e)
                continue
            for album in discog:
                add(album)
        for album in existing:
            add(album)
        return merged

    def searchAlbumsForQuery(self, text, includeEP=True):
        """Album search that also loads a matching artist's full album list."""
        artistResult = self.search(text, Type.Artist, offset=0, limit=SEARCH_PAGE_SIZE)
        artists = self.getSearchResultItems(artistResult, Type.Artist)
        if self.findMatchingSearchArtists(text, artists):
            result = self.search(text, Type.Album, offset=0, limit=SEARCH_PAGE_SIZE)
        else:
            result = self.searchAll(text, Type.Album)
        albums = self.mergeMatchingArtistAlbums(
            text,
            self.getSearchResultItems(result, Type.Album),
            artists,
            includeEP=includeEP,
        )
        return self.preferAtmosSearchAlbums(albums)

    def getLyrics(self, id) -> Lyrics:
        data = self._get(f'tracks/{str(id)}/lyrics', urlpre='https://api.tidal.com/v1/')
        return aigpy.model.dictToModel(data, Lyrics())

    def getItems(self, id, type: Type):
        if type == Type.Playlist:
            data = self._getItems('playlists/' + str(id) + "/items")
        elif type == Type.Album:
            data = self._getItems('albums/' + str(id) + "/items")
        elif type == Type.Mix:
            data = self._getItems('mixes/' + str(id) + '/items')
        else:
            raise Exception("invalid Type!")

        tracks = []
        videos = []
        for item in data:
            itemType = item.get('type')
            payload = item.get('item') or {}
            if itemType == 'track':
                if payload.get('streamReady', True):
                    tracks.append(aigpy.model.dictToModel(payload, Track()))
                else:
                    report_warning(f"Skipped unavailable track: {payload.get('title', payload.get('id', 'unknown'))}")
            elif itemType == 'video':
                videos.append(aigpy.model.dictToModel(payload, Video()))
        return tracks, videos

    def getArtistAlbums(self, id, includeEP=False):
        cache = self._artistAlbumsCache
        cache_key = (str(id), bool(includeEP))
        if cache_key in cache:
            return list(cache[cache_key])

        data = self._getItems(f'artists/{str(id)}/albums')
        albums = list(aigpy.model.dictToModel(item, Album()) for item in data)
        if includeEP:
            data = self._getItems(f'artists/{str(id)}/albums', {"filter": "EPSANDSINGLES"})
            albums += list(aigpy.model.dictToModel(item, Album()) for item in data)
        cache[cache_key] = list(albums)
        return albums

    def preferAtmosSearchAlbums(self, albums):
        """Insert Atmos catalog twins for stereo album search hits when missing.

        TIDAL album search often omits Dolby Atmos releases even when a stereo
        LOSSLESS row for the same title is present.
        """
        if not albums:
            return []

        seen = set()
        enriched = []
        for album in albums:
            album_id = str(getattr(album, "id", "") or "")
            if album_id and album_id in seen:
                continue
            if album_id:
                seen.add(album_id)
            enriched.append(album)

            if self._hasAtmosMode(album):
                continue
            twin = self.findAtmosAlbumVariant(album)
            twin_id = str(getattr(twin, "id", "") or "") if twin is not None else ""
            if not twin_id or twin_id in seen or twin_id == album_id:
                continue
            seen.add(twin_id)
            enriched.append(twin)
        return enriched

    def getArtistVideos(self, id):
        data = self._getItems(f'artists/{str(id)}/videos')
        videos = []
        for item in data:
            if isinstance(item, dict) and item.get('type') == 'video' and 'item' in item:
                item = item['item']
            videos.append(aigpy.model.dictToModel(item, Video()))
        return videos

    def _decodeManifestDataUri(self, uri):
        if not isinstance(uri, str) or ',' not in uri:
            raise TidalStreamUnavailable('Stream manifest is empty.')
        header, payload = uri.split(',', 1)
        if ';base64' not in header.lower():
            raise TidalStreamUnavailable('Stream manifest encoding is unsupported.')
        return self._decodeManifest(payload)

    def _decodeManifest(self, payload):
        if not isinstance(payload, str) or len(payload) > 4 * ((MAX_MANIFEST_BYTES + 2) // 3):
            raise TidalStreamUnavailable('Stream manifest is empty or too large.')
        try:
            decoded = base64.b64decode(payload, validate=True)
            if len(decoded) > MAX_MANIFEST_BYTES:
                raise ValueError('Manifest is too large.')
            return decoded.decode('utf-8')
        except (ValueError, UnicodeDecodeError) as error:
            raise TidalStreamUnavailable('Stream manifest is invalid.') from error

    def _dashStreamUrl(self, track_id, sound_quality, xmldata, **facts):
        try:
            representation = best_dash_representation(xmldata)
        except ProtectedManifestError as error:
            raise TidalStreamUnavailable(str(error)) from error
        ret = StreamUrl()
        ret.trackid = track_id
        ret.soundQuality = sound_quality
        ret.manifestMimeType = 'application/dash+xml'
        ret.codec = representation.get('codec') or aigpy.string.getSub(xmldata, 'codecs="', '"')
        ret.encryptionKey = ''
        ret.urls = representation['urls']
        media_type = representation.get('mimeType') or ''
        ret.container = 'mp4' if not media_type or 'mp4' in media_type.lower() else media_type
        ret.bitDepth = representation.get('bitDepth') or facts.get('bitDepth')
        ret.sampleRate = representation.get('sampleRate') or facts.get('sampleRate')
        ret.bandwidth = representation.get('bandwidth')
        ret.channels = representation.get('channels')
        ret.representationId = representation.get('id')
        ret.manifestHash = facts.get('manifestHash')
        for field in REPLAY_GAIN_FIELDS:
            setattr(ret, field, facts.get(field))
        if ret.urls:
            ret.url = ret.urls[0]
        return ret

    def _openApiLoudnessFacts(self, attrs):
        """Map trackManifests normalization data onto StreamUrl loudness fields."""
        facts = {}
        for scope in ('track', 'album'):
            data = attrs.get(f'{scope}AudioNormalizationData')
            if isinstance(data, dict):
                facts[f'{scope}ReplayGain'] = data.get('replayGain')
                facts[f'{scope}PeakAmplitude'] = data.get('peakAmplitude')
        return facts

    def _openApiFormatsForQuality(self, quality: AudioQuality):
        if quality in (AudioQuality.Max, AudioQuality.Master):
            return ['FLAC_HIRES', 'FLAC']
        return ['FLAC']

    def _openApiManifestUsages(self):
        return ('DOWNLOAD', 'PLAYBACK')

    def _isRetryableManifestError(self, error):
        if not isinstance(error, TidalApiError):
            return False
        if self._isStaleClientError(error):
            # Retry a different configured quality, not every usage/format
            # permutation of a client the manifest service just rejected.
            return False
        # Permanent entitlement blocks are not fixed by switching DOWNLOAD↔PLAYBACK.
        # Retrying doubles rate-limited OpenAPI traffic for no gain (e.g. Atmos on stereo).
        if 'CLIENT_NOT_ENTITLED' in error.errorCodes:
            return False
        if 'PREREQUISITE_MISSING' in error.errorCodes:
            return True
        # Other 403/404/405 can still be usage- or format-specific.
        return error.statusCode in (403, 404, 405)

    def _getOpenApiTrackManifest(self, id, formats, usages=None):
        formats = list(formats)
        formatAttempts = [formats]
        if len(formats) > 1:
            # HTTP 403 PREREQUISITE_MISSING can be triggered by the hi-res
            # format alone; retry with only the base format before giving up.
            formatAttempts.append(formats[-1:])

        last_error = None
        for usage in usages or self._openApiManifestUsages():
            for attemptFormats in formatAttempts:
                try:
                    attributes = self._getOpenApiTrackManifestOnce(id, attemptFormats, usage)
                except TidalApiError as e:
                    last_error = e
                    if not self._isRetryableManifestError(e):
                        raise
                    logging.debug(
                        "Track manifest usage=%s formats=%s unavailable, trying next option: %s",
                        usage,
                        attemptFormats,
                        e,
                    )
                    continue

                presentation = str(attributes.get('trackPresentation') or 'FULL').strip().upper()
                if presentation == 'PREVIEW':
                    # DOWNLOAD can return a valid, full-fidelity manifest that
                    # contains only a short preview. Codec/sample-rate checks
                    # cannot detect that truncation, so retry the same formats
                    # with PLAYBACK and never report a preview as completed.
                    message = 'TIDAL returned a preview-only stream instead of the full track'
                    reason = str(attributes.get('previewReason') or '').strip().upper()
                    if reason:
                        message += f' ({PREVIEW_REASONS.get(reason, reason)})'
                    last_error = TidalStreamUnavailable(message + '.')
                    logging.debug(
                        "Track manifest usage=%s formats=%s returned PREVIEW; trying next usage.",
                        usage,
                        attemptFormats,
                    )
                    break
                return attributes
        raise last_error

    def _getOpenApiTrackManifestOnce(self, id, formats, usage):
        params = [
            ('manifestType', 'MPEG_DASH'),
            ('uriScheme', 'DATA'),
            ('usage', usage),
            ('adaptive', 'false'),
        ]
        for item in formats:
            params.append(('formats', item))

        response = None
        try:
            refreshedToken = False
            rateLimitBudget = RateLimitWaitBudget()
            # Mirrors _getOnce: only asset-not-ready responses consume attempts;
            # 429s are bounded by the wait budget and token refresh happens once.
            attempt = 0
            while attempt < PLAYBACK_ASSET_NOT_READY_ATTEMPTS:
                check_cancelled()
                self._waitForStreamRequestQuota()
                with self._authStateLock:
                    request_generation = self._sessionGeneration
                    authorization = f'Bearer {self.key.accessToken}'
                response = self.session.get(
                    f'https://openapi.tidal.com/v2/trackManifests/{str(id)}',
                    headers={
                        'authorization': authorization,
                        'Accept': 'application/vnd.api+json',
                    },
                    params=params,
                    timeout=REQUEST_TIMEOUT,
                    allow_redirects=False,
                )

                if response.status_code == 429:
                    self._backOffForRateLimit("Track manifest request", response, rateLimitBudget)
                    continue

                if response.status_code == 401 and self._isAssetNotReady(response):
                    self._backOffForAssetNotReady(response, attempt)
                    attempt += 1
                    continue

                if (response.status_code == 401 and not refreshedToken
                        and self._refreshSavedAccessToken(expectedGeneration=request_generation)):
                    refreshedToken = True
                    response.close()
                    continue

                break

            if self._isStaleClientResponse(response):
                raise self._playbackClientError(
                    f'openapi/v2/trackManifests/{id}', f'{",".join(formats)} ({usage})',
                )
            if response is None or response.status_code != 200:
                raise self._httpError("Track manifest request", response)

            try:
                data = response.json()
            except ValueError as error:
                raise TidalApiError(
                    "Track manifest request failed: TIDAL returned invalid JSON.",
                    response.status_code,
                ) from error
            if not isinstance(data, dict):
                raise TidalApiError(
                    "Track manifest request failed: TIDAL returned an invalid JSON payload.",
                    response.status_code,
                )
            resource = data.get('data')
            attributes = resource.get('attributes') if isinstance(resource, dict) else None
            if not isinstance(attributes, dict):
                raise TidalApiError(
                    "Track manifest request failed: response attributes are missing.",
                    response.status_code,
                )
            self._rewardStreamRequest()
            return attributes
        finally:
            if response is not None:
                response.close()

    def _openApiFlacSoundQuality(self, formats):
        available = set(formats or [])
        if 'FLAC_HIRES' in available:
            return 'HI_RES_LOSSLESS'
        if 'FLAC' in available:
            return 'LOSSLESS'
        return None

    def _getAtmosStreamUrl(self, id):
        track_id = str(id)
        if track_id in self._atmosUnavailableTrackIds:
            raise TidalStreamUnavailable("Dolby Atmos stream is not available for this track.")

        try:
            attrs = self._getOpenApiTrackManifest(id, ['EAC3_JOC'])
        except DownloadCancelled:
            raise
        except Exception as e:
            if self._isPermanentAtmosUnavailableError(e):
                self._atmosUnavailableTrackIds.add(track_id)
            raise

        formats = attrs.get('formats') or []
        if 'EAC3_JOC' not in formats:
            self._atmosUnavailableTrackIds.add(track_id)
            raise TidalStreamUnavailable("Dolby Atmos stream is not available for this track.")

        uri = attrs.get('uri') or ''
        if ',' not in uri:
            self._atmosUnavailableTrackIds.add(track_id)
            raise TidalStreamUnavailable("Dolby Atmos manifest is empty.")

        xmldata = self._decodeManifestDataUri(uri)
        ret = self._dashStreamUrl(id, 'DOLBY_ATMOS', xmldata, manifestHash=attrs.get('hash'),
                                  **self._openApiLoudnessFacts(attrs))
        self._atmosUnavailableTrackIds.discard(track_id)
        return ret

    def _isPermanentAtmosUnavailableError(self, error):
        if isinstance(error, TidalStreamUnavailable):
            return True
        if not isinstance(error, TidalApiError):
            return False
        # Only cache catalog/entitlement misses. Generic 403/404 can be
        # transient CDN/auth glitches that Retry Failed should try again.
        return 'CLIENT_NOT_ENTITLED' in error.errorCodes

    def _getOpenApiFlacStreamUrl(self, id, quality: AudioQuality):
        requested_formats = self._openApiFormatsForQuality(quality)
        attrs = self._getOpenApiTrackManifest(id, requested_formats)
        formats = attrs.get('formats') or []
        sound_quality = self._openApiFlacSoundQuality(formats)
        if sound_quality is None:
            raise TidalStreamUnavailable("Lossless FLAC stream is not available for this track.")

        uri = attrs.get('uri') or ''
        if ',' not in uri:
            raise TidalStreamUnavailable("Lossless FLAC manifest is empty.")

        xmldata = self._decodeManifestDataUri(uri)
        return self._dashStreamUrl(id, sound_quality, xmldata, manifestHash=attrs.get('hash'),
                                   **self._openApiLoudnessFacts(attrs))

    def _getAudioStreamUrlForQuality(self, id, quality: AudioQuality):
        chain = []
        if quality == AudioQuality.Atmos:
            # Atmos is OpenAPI-only. Do not probe standard playback with the
            # accidental HI_RES mapping — that wastes a limited call and is not
            # the next quality the user configured (use quality-priority instead).
            chain.append(lambda: self._getAtmosStreamUrl(id))
        else:
            if quality in (AudioQuality.HiFi, AudioQuality.Max, AudioQuality.Master):
                chain.append(lambda q=quality: self._getOpenApiFlacStreamUrl(id, q))
            chain.append(lambda: self._getStandardStreamUrl(id, quality))

        last_error = None
        last_stream = None
        for index, getter in enumerate(chain):
            try:
                stream = getter()
                mismatch = self._streamQualityMismatch(stream, quality)
                if mismatch is not None and index < len(chain) - 1:
                    last_error = mismatch
                    last_stream = stream
                    continue
                return stream
            except DownloadCancelled:
                raise
            except Exception as e:
                last_error = e
                if index < len(chain) - 1 and self._shouldSkipOpenApiFallback(e):
                    break
        if last_stream is not None:
            return last_stream
        raise last_error

    def _audioQualityParam(self, quality: AudioQuality):
        if quality == AudioQuality.Normal:
            return "LOW"
        if quality == AudioQuality.High:
            return "HIGH"
        if quality == AudioQuality.HiFi:
            return "LOSSLESS"
        if quality in (AudioQuality.Max, AudioQuality.Master):
            return "HI_RES_LOSSLESS"
        return "HI_RES"

    def _audioQualityLabel(self, quality: AudioQuality):
        return audio_quality_label(quality) if isinstance(quality, AudioQuality) else str(quality)

    def _streamAudioQuality(self, stream):
        return SOUND_QUALITIES.get((getattr(stream, 'soundQuality', None) or '').upper())

    def _streamQualityMismatch(self, stream, requestedQuality):
        actualQuality = self._streamAudioQuality(stream)
        if actualQuality == requestedQuality:
            return None

        actualLabel = getattr(stream, 'soundQuality', None) or 'unknown'
        return TidalStreamUnavailable(
            f"Requested {self._audioQualityLabel(requestedQuality)} but TIDAL returned {actualLabel}."
        )

    def _fallbackReason(self, error):
        if isinstance(error, TidalPlaybackClientError):
            return "playback client rejected the requested format"
        if isinstance(error, TidalStreamUnavailable):
            return "requested format is unavailable"
        if isinstance(error, TidalApiError):
            if 'CLIENT_NOT_ENTITLED' in error.errorCodes:
                return "requested format is not allowed for this account or track"
            if 'PREREQUISITE_MISSING' in error.errorCodes:
                return "requested format prerequisites are missing for this account"
            if error.statusCode == 403:
                return "requested format was blocked"
        return "requested format failed"

    def _annotateStreamFallback(self, stream, requestedQuality, actualQuality, fallbackError):
        stream.requestedQuality = self._audioQualityLabel(requestedQuality)
        if fallbackError is None:
            return stream

        stream.fallbackQuality = self._audioQualityLabel(actualQuality)
        stream.fallbackReason = self._fallbackReason(fallbackError)
        stream.fallbackError = str(fallbackError)
        return stream

    def _isStreamFallbackError(self, error):
        if isinstance(error, TidalStreamUnavailable):
            return True
        if isinstance(error, TidalApiError):
            if 'CLIENT_NOT_ENTITLED' in error.errorCodes:
                return True
            return error.statusCode == 403
        message = str(error)
        return "CLIENT_NOT_ENTITLED" in message or "HTTP 403" in message

    def _isManifestFallbackError(self, error):
        if isinstance(error, TidalPlaybackClientError):
            return True
        if self._isRateLimitError(error) or self._isStaleClientError(error):
            return False
        if self._isStreamFallbackError(error):
            return True
        text = str(error or "").lower()
        # HTTP failures are TidalApiErrors classified above; the generic
        # "Get operation failed" exception covers exhausted catalog retries.
        if not isinstance(error, TidalApiError) and "get operation failed" in text:
            return True
        return "not ready for playback" in text or "asset is not ready" in text

    def _normalizeAudioQuality(self, quality):
        if isinstance(quality, AudioQuality):
            return quality
        return Settings().getAudioQualityOrNone(quality)

    def _getStandardStreamUrl(self, id, quality: AudioQuality):
        audio_param = self._audioQualityParam(quality)
        if self._isPlaybackParamBlocked(audio_param):
            raise TidalStreamUnavailable(
                f"Playback API is unavailable for {audio_param}; using OpenAPI manifest."
            )

        paras = {
            "audioquality": audio_param,
            "playbackmode": "STREAM",
            "assetpresentation": "FULL",
        }
        try:
            data = self._getPlaybackData(id, paras)
        except DownloadCancelled:
            raise
        except Exception as e:
            self._markPlaybackParamBlocked(audio_param, e)
            raise
        resp = aigpy.model.dictToModel(data, StreamRespond())
        if str(resp.assetPresentation or '').upper() == 'PREVIEW':
            raise TidalStreamUnavailable('TIDAL returned a preview-only stream instead of the full track.')
        mime_type = resp.manifestMimeType or ''

        if "vnd.tidal.bt" in mime_type:
            manifest = json.loads(self._decodeManifest(resp.manifest))
            ret = StreamUrl()
            ret.trackid = resp.trackid
            ret.soundQuality = resp.audioQuality
            ret.manifestMimeType = resp.manifestMimeType
            ret.codec = manifest['codecs']
            ret.encryptionKey = manifest['keyId'] if 'keyId' in manifest else ""
            ret.url = manifest['urls'][0]
            ret.urls = [ret.url]
            ret.container = manifest.get('mimeType', '')
            ret.bitDepth = resp.bitDepth or manifest.get('bitDepth')
            ret.sampleRate = resp.sampleRate or manifest.get('sampleRate')
            for field in REPLAY_GAIN_FIELDS:
                setattr(ret, field, getattr(resp, field, None))
            return ret
        elif "dash+xml" in mime_type:
            xmldata = self._decodeManifest(resp.manifest)
            return self._dashStreamUrl(
                resp.trackid,
                resp.audioQuality,
                xmldata,
                bitDepth=resp.bitDepth,
                sampleRate=resp.sampleRate,
                **{field: getattr(resp, field, None) for field in REPLAY_GAIN_FIELDS},
            )

        raise TidalStreamUnavailable(f"Unsupported audio manifest type: {mime_type or 'unknown'}")

    def _streamCacheKey(self, id, qualities):
        return (self._sessionGeneration, self.key.userId, self.key.countryCode,
                self.apiKey.get('clientId'), str(id), tuple(quality.name for quality in qualities))

    def _getCachedStream(self, key):
        now = time.monotonic()
        with self._streamCacheLock:
            cached = self._streamCache.get(key)
            if cached is None:
                return None
            created, stream = cached
            if now - created > STREAM_CACHE_TTL_SECONDS:
                self._streamCache.pop(key, None)
                return None
            self._streamCache.move_to_end(key)
            return copy.deepcopy(stream)

    def _cacheStream(self, key, stream):
        now = time.monotonic()
        with self._streamCacheLock:
            # OrderedDict keeps insertion/access order, allowing expired and LRU
            # entries to be removed in O(1) instead of scanning the full cache.
            while self._streamCache:
                oldestKey = next(iter(self._streamCache))
                created, _ = self._streamCache[oldestKey]
                if now - created <= STREAM_CACHE_TTL_SECONDS:
                    break
                self._streamCache.popitem(last=False)
            self._streamCache.pop(key, None)
            while len(self._streamCache) >= STREAM_CACHE_MAX_ITEMS:
                self._streamCache.popitem(last=False)
            self._streamCache[key] = (now, copy.deepcopy(stream))

    def getStreamUrlByPriority(self, id, qualities):
        priority = []
        for quality in qualities or []:
            normalized = self._normalizeAudioQuality(quality)
            if normalized is not None and normalized not in priority:
                priority.append(normalized)
        if not priority:
            priority = [AudioQuality.Normal]

        # Keep the original request in the cache key and download diagnostics.
        # TIDAL retired MQA in July 2024. Legacy Master profiles should request
        # its FLAC replacement, not HI_RES or an impossible exact MQA match.
        cacheKey = self._streamCacheKey(id, priority)
        requestedQuality = priority[0]
        priority = playback_quality_priority(priority)
        cached = self._getCachedStream(cacheKey)
        if cached is not None:
            return cached

        # One stream resolve at a time across multi-thread downloads.
        with self._streamResolveLock:
            cached = self._getCachedStream(cacheKey)
            if cached is not None:
                return cached

            lastError = None
            if requestedQuality == AudioQuality.Master:
                lastError = TidalStreamUnavailable("Master (MQA) was retired by TIDAL; using lossless FLAC.")
            for index, item in enumerate(priority):
                try:
                    stream = self._getAudioStreamUrlForQuality(id, item)
                    mismatch = self._streamQualityMismatch(stream, item)
                    if mismatch is not None:
                        lastError = mismatch
                        if index == len(priority) - 1:
                            raise mismatch
                        continue
                    stream = self._annotateStreamFallback(stream, requestedQuality, item, lastError)
                    self._cacheStream(cacheKey, stream)
                    return stream
                except DownloadCancelled:
                    raise
                except Exception as e:
                    lastError = e
                    if index == len(priority) - 1 or not self._isManifestFallbackError(e):
                        raise
            raise lastError

    def getStreamUrl(self, id, quality: AudioQuality):
        # Share stream-manifest cache with the priority path used by downloads.
        return self.getStreamUrlByPriority(id, audio_quality_fallbacks(quality))

    def getVideoStreamUrl(self, id, quality: VideoQuality):
        paras = {"videoquality": "HIGH", "playbackmode": "STREAM", "assetpresentation": "FULL"}
        data = self._getPlaybackData(id, paras, media='videos')
        resp = aigpy.model.dictToModel(data, StreamRespond())
        if str(resp.assetPresentation or '').upper() == 'PREVIEW':
            raise TidalStreamUnavailable('TIDAL returned a preview-only stream instead of the full video.')

        if "vnd.tidal.emu" in (resp.manifestMimeType or ''):
            manifest = json.loads(self._decodeManifest(resp.manifest))
            array = self._getResolutionList(manifest['urls'][0])
            eligible = [item for item in array if int(item.resolutions[1]) <= quality.value]
            return (eligible or array[:1])[-1]
        raise TidalStreamUnavailable(f"Unsupported video manifest type: {resp.manifestMimeType or 'unknown'}")

    def getTrackContributors(self, id):
        return self._get(f'tracks/{str(id)}/contributors')

    def getCoverUrl(self, sid, width="320", height="320"):
        if sid is None:
            return ""
        return f"https://resources.tidal.com/images/{sid.replace('-', '/')}/{width}x{height}.jpg"

    def _artistList(self, artists):
        if isinstance(artists, (list, tuple)):
            return [item for item in artists if item is not None]
        return []

    def getArtistsID(self, artists=None):
        return ", ".join(
            str(getattr(item, 'id', None))
            for item in self._artistList(artists)
            if getattr(item, 'id', None) is not None
        )

    def getArtistsName(self, artists=None):
        return ", ".join(
            getattr(item, 'name', None)
            for item in self._artistList(artists)
            if getattr(item, 'name', None)
        )

    def _hasAtmosMode(self, data) -> bool:
        modes = getattr(data, "audioModes", None) or []
        return any(str(mode).upper() == "DOLBY_ATMOS" for mode in modes)

    def getFlag(self, data, type: Type, short=True, separator=" / "):
        master = False
        atmos = False
        explicit = False
        if type == Type.Album or type == Type.Track:
            if data.audioQuality == "HI_RES":
                master = True
            # Atmos catalog rows often report audioQuality=LOW; audioModes is the real signal.
            if self._hasAtmosMode(data):
                atmos = True
            if data.explicit is True:
                explicit = True
        if type == Type.Video:
            if data.explicit is True:
                explicit = True
        if not master and not atmos and not explicit:
            return ""
        array = []
        if master:
            array.append("M" if short else "Master")
        if atmos:
            array.append("A" if short else "Dolby Atmos")
        if explicit:
            array.append("E" if short else "Explicit")
        return separator.join(array)

    def _normalizeCatalogTitle(self, title) -> str:
        text = (title or "").strip().lower()
        return " ".join(text.split())

    def findAtmosAlbumVariant(self, album: Album):
        """Return a Dolby Atmos catalog twin for a stereo album, or the album itself.

        TIDAL keeps Atmos mixes as separate album/track IDs. Search often ranks the
        stereo LOSSLESS release first; the Atmos release usually has audioQuality=LOW
        and audioModes containing DOLBY_ATMOS.
        """
        if album is None:
            return None
        if self._hasAtmosMode(album):
            return album

        album_id = str(getattr(album, "id", "") or "")
        if album_id and album_id in self._atmosAlbumTwinCache:
            cached = self._atmosAlbumTwinCache[album_id]
            return album if cached is None else cached

        artist_id = None
        artist = getattr(album, "artist", None)
        if artist is not None and getattr(artist, "id", None) is not None:
            artist_id = artist.id
        if artist_id is None:
            for item in self._artistList(getattr(album, "artists", None)):
                if getattr(item, "id", None) is not None:
                    artist_id = item.id
                    break
        if artist_id is None:
            if album_id:
                self._atmosAlbumTwinCache[album_id] = None
            return None

        target_title = self._normalizeCatalogTitle(getattr(album, "title", None))
        if not target_title:
            if album_id:
                self._atmosAlbumTwinCache[album_id] = None
            return None

        try:
            candidates = self.getArtistAlbums(artist_id, includeEP=True) or []
        except DownloadCancelled:
            raise
        except Exception as e:
            logging.info("Unable to look up Atmos album variant for album %s: %s", getattr(album, "id", ""), e)
            return None

        matches = []
        for candidate in candidates:
            if not self._hasAtmosMode(candidate):
                continue
            if self._normalizeCatalogTitle(getattr(candidate, "title", None)) != target_title:
                continue
            matches.append(candidate)
        if not matches:
            if album_id:
                self._atmosAlbumTwinCache[album_id] = None
            return None

        def score(candidate):
            track_delta = abs(
                int(getattr(candidate, "numberOfTracks", 0) or 0)
                - int(getattr(album, "numberOfTracks", 0) or 0)
            )
            same_explicit = int(bool(getattr(candidate, "explicit", False)) != bool(getattr(album, "explicit", False)))
            return (track_delta, same_explicit, str(getattr(candidate, "id", "")))

        best = sorted(matches, key=score)[0]
        if str(getattr(best, "id", "")) == str(getattr(album, "id", "")):
            if album_id:
                self._atmosAlbumTwinCache[album_id] = None
            return album
        if album_id:
            self._atmosAlbumTwinCache[album_id] = best
        return best

    def findAtmosTrackVariant(self, track: Track):
        """Return a Dolby Atmos catalog twin for a stereo track when available."""
        if track is None:
            return None
        if self._hasAtmosMode(track):
            return track

        track_id = str(getattr(track, "id", "") or "")
        if track_id and track_id in self._atmosTrackTwinCache:
            return self._atmosTrackTwinCache[track_id]

        album_ref = getattr(track, "album", None)
        album_id = getattr(album_ref, "id", None) if album_ref is not None else None
        if album_id is None:
            if track_id:
                self._atmosTrackTwinCache[track_id] = None
            return None

        try:
            album = self.getAlbum(album_id)
        except DownloadCancelled:
            raise
        except Exception as e:
            logging.info("Unable to load album %s for Atmos track variant: %s", album_id, e)
            return None

        atmos_album = self.findAtmosAlbumVariant(album)
        if atmos_album is None or str(getattr(atmos_album, "id", "")) == str(album_id):
            if track_id:
                self._atmosTrackTwinCache[track_id] = None
            return None

        try:
            atmos_tracks, _ = self.getItems(atmos_album.id, Type.Album)
        except DownloadCancelled:
            raise
        except Exception as e:
            logging.info("Unable to list Atmos album %s tracks: %s", getattr(atmos_album, "id", ""), e)
            return None

        target_title = self._normalizeCatalogTitle(getattr(track, "title", None))
        target_isrc = (getattr(track, "isrc", None) or "").strip().upper()
        target_number = getattr(track, "trackNumber", None)
        target_volume = getattr(track, "volumeNumber", None)

        matched = None
        for candidate in atmos_tracks or []:
            if target_isrc and (getattr(candidate, "isrc", None) or "").strip().upper() == target_isrc:
                matched = candidate
                break
        if matched is None:
            for candidate in atmos_tracks or []:
                if target_number is not None and getattr(candidate, "trackNumber", None) == target_number:
                    if target_volume is None or getattr(candidate, "volumeNumber", None) == target_volume:
                        if self._normalizeCatalogTitle(getattr(candidate, "title", None)) == target_title:
                            matched = candidate
                            break
        if matched is None:
            for candidate in atmos_tracks or []:
                if self._normalizeCatalogTitle(getattr(candidate, "title", None)) == target_title:
                    matched = candidate
                    break

        if track_id:
            self._atmosTrackTwinCache[track_id] = matched
        return matched

    def parseUrl(self, url):
        url = str(url).strip()
        candidate = url
        if re.match(r'(?i)^(?:www\.|listen\.)?tidal\.com(?=[:/]|$)', candidate):
            candidate = 'https://' + candidate
        try:
            parsed = urlparse(candidate)
            hostname = (parsed.hostname or '').lower()
            valid = (parsed.scheme.lower() in ('https', 'http')
                     and hostname in ('tidal.com', 'www.tidal.com', 'listen.tidal.com')
                     and parsed.username is None and parsed.password is None
                     and parsed.port in (None, 80, 443))
        except ValueError:
            valid = False
        if not valid:
            return Type.Null, url

        path_parts = [unquote(part) for part in parsed.path.split('/') if part]
        lowered = [part.lower() for part in path_parts]
        type_by_name = {item.name.lower(): item for item in Type if item != Type.Null}
        for index in range(len(lowered) - 2, -1, -1):
            item = type_by_name.get(lowered[index])
            if item is not None:
                identifier = path_parts[index + 1]
                pattern = r'[0-9]+' if item in (Type.Track, Type.Album, Type.Video, Type.Artist) else r'[A-Za-z0-9_-]+'
                if len(identifier) <= 128 and re.fullmatch(pattern, identifier):
                    return item, identifier
                return Type.Null, url
        return Type.Null, url

    def _isProbeableLookupError(self, error):
        """True when type probing should try the next media type."""
        if self._isRateLimitError(error) or self._isStaleClientError(error):
            return False
        if isinstance(error, TidalApiError):
            # Auth / entitlement / client errors must not look like "not found".
            if error.statusCode in (401, 403):
                return False
            if error.statusCode in (400, 404, 405, 406, 410, 422):
                return True
            # Unexpected server / transport-ish API failures should surface.
            return False
        if isinstance(error, (requests.RequestException, OSError, TimeoutError)):
            return False
        text = str(error or "").lower()
        # Common not-found / wrong-type probe noise.
        if any(token in text for token in ("not found", "no result", "resource not found")):
            return True
        if "404" in text:
            return True
        return False

    def getByString(self, string):
        if aigpy.string.isNull(string):
            raise Exception("Please enter something.")

        etype, sid = self.parseUrl(string)
        if etype == Type.Null and not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', sid):
            raise ValueError('Enter a valid TIDAL catalog URL or media ID.')
        lastError = None
        for item in Type:
            if etype != Type.Null and etype != item:
                continue
            if item == Type.Null:
                continue
            try:
                obj = self.getTypeData(sid, item)
                return item, obj
            except DownloadCancelled:
                raise
            except Exception as e:
                lastError = e
                # Surface auth, entitlement, throttling, and network problems
                # instead of masking them as a generic "No result." while probing.
                if not self._isProbeableLookupError(e):
                    raise
                continue

        if lastError is not None and not self._isProbeableLookupError(lastError):
            raise lastError
        raise Exception("No result.")

# Singleton
TIDAL_API = TidalAPI()
