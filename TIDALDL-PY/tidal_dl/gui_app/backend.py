from __future__ import annotations

import copy
import json
import math
import os
import re
import time
from pathlib import Path
from uuid import uuid4
from dataclasses import dataclass, replace, field
from types import SimpleNamespace
from typing import Callable, Iterable, List, Optional

import aigpy

from .. import apiKey, updater
from ..diagnostics import runDoctor
from ..enums import SOUND_QUALITIES, AudioQuality, Type, VideoQuality, audio_quality_label
from ..events import loginByConfig, logout, start, start_type
from ..download import FAILED_TRACKS_FILE, downloadTrack, downloadVideo
from ..lang.language import LANG
from ..paths import PATHS, downloadRoot, openPath
from ..settings import SETTINGS, TOKEN, syncPlaybackRateLimiter, _atomicWrite
from ..runtime import DownloadCancelled, check_cancelled, job_context, configure_logging, redact, sleep
from ..tidal import TIDAL_API
from .supporters import bundled_supporters, load_supporters


LogCallback = Optional[Callable[[str], None]]


@dataclass
class AuthStatus:
    user_id: Optional[str]
    country_code: Optional[str]
    expires_after: float
    has_token: bool
    # True only after this poll completed a new device-login grant.
    # Existing saved tokens must not count as "login complete".
    fresh_login: bool = False
    poll_interval: int = 0

    @property
    def label(self) -> str:
        if not self.has_token:
            return "Signed out"
        if self.user_id:
            return f"Signed in as {self.user_id}"
        return "Token saved"

    @property
    def expires_label(self) -> str:
        if not self.expires_after:
            return "Unknown"
        seconds = int(self.expires_after - time.time())
        if seconds <= 0:
            return "Expired"
        hours = seconds // 3600
        minutes = (seconds % 3600) // 60
        if hours:
            return f"{hours}h {minutes}m"
        return f"{minutes}m"

    @property
    def expiry_summary(self) -> str:
        label = self.expires_label
        if label == "Unknown":
            return "expiry unknown"
        if label == "Expired":
            return "session expired"
        return f"expires in {label}"


@dataclass
class AuthChallenge:
    url: str
    user_code: str
    expires_in: int
    interval: int


@dataclass
class SearchItem:
    kind: Type
    title: str
    artists: str
    quality: str
    identifier: str
    duration: str
    source: object
    video_only: bool = False
    status: str = "Queued"
    progress_percent: int = 0
    progress_label: str = ""
    job_id: str = field(default_factory=lambda: uuid4().hex)
    actual_quality: str = ""
    status_detail: str = ""
    failed_track_ids: List[str] = field(default_factory=list)
    failed_video_ids: List[str] = field(default_factory=list)
    failed_video_album_ids: dict[str, List[str]] = field(default_factory=dict)
    retry_failed_media_only: bool = False


def queue_item(item, video_only=False):
    return replace(item, source=copy.deepcopy(item.source), video_only=video_only,
                   job_id=uuid4().hex, status='Queued', progress_percent=0,
                   progress_label='', actual_quality='', status_detail='',
                   failed_track_ids=[], failed_video_ids=[], failed_video_album_ids={},
                   retry_failed_media_only=False)


def _media_ids(values):
    """Keep only catalog IDs from persisted queue data."""
    if not isinstance(values, list):
        return []
    return list(dict.fromkeys(str(value) for value in values if str(value).isdigit()))


def _video_album_ids(values, video_ids):
    """Retain valid album contexts only for videos still awaiting retry."""
    if not isinstance(values, dict):
        return {}
    result = {}
    for identifier in video_ids:
        albums = _media_ids(values.get(identifier))
        if albums:
            result[identifier] = albums
    return result


def _failed_tracks_since(path: Path, offset: int):
    """Read the track links written to this job's failure log interval."""
    try:
        with path.open('rb') as source:
            source.seek(0, os.SEEK_END)
            if source.tell() < offset:
                return []
            source.seek(offset)
            text = source.read().decode('utf-8', errors='replace')
    except OSError:
        return []
    return list(dict.fromkeys(re.findall(r'^https://tidal\.com/browse/track/(\d+)\s*$', text, re.MULTILINE)))


def queue_identity(item):
    """Match catalog rows and typed TIDAL links without a network lookup."""
    kind, identifier = item.kind, item.identifier
    if kind == Type.Null:
        kind, identifier = TIDAL_API.parseUrl(str(item.source))
    return kind, str(identifier), bool(item.video_only and kind != Type.Video)


def _duration_label(seconds) -> str:
    try:
        seconds = int(seconds or 0)
    except (TypeError, ValueError):
        return ""
    if seconds <= 0:
        return ""
    minutes, secs = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes}:{secs:02d}"


def _artists_label(item) -> str:
    artists = getattr(item, "artists", None)
    if isinstance(artists, Iterable) and not isinstance(artists, (str, bytes)):
        names = [getattr(artist, "name", "") for artist in artists]
        return ", ".join(name for name in names if name)
    artist = getattr(item, "artist", None)
    return getattr(artist, "name", "") or ""


def _item_title(item) -> str:
    title = getattr(item, "title", None) or getattr(item, "name", None) or "Untitled"
    # TIDAL keeps "Extended Mix", "Remastered", etc. apart from the title; show it
    # the way saved track names and tags do so remixes are distinguishable.
    version = str(getattr(item, "version", None) or "").strip()
    return f"{title} ({version})" if version else title


def _item_quality(item, kind: Type | None = None) -> str:
    """Catalog quality plus Atmos/Master/Explicit flags when present.

    Atmos releases often report audioQuality=LOW. Without the audioModes flag
    they look worse than stereo LOSSLESS results even though they are the only
    IDs that can download Dolby Atmos.
    """
    quality = getattr(item, "audioQuality", None) or getattr(item, "quality", None) or ""
    if quality in SOUND_QUALITIES:
        # Show the names used by Settings (Max, HiFi, ...) instead of API constants.
        quality = audio_quality_label(SOUND_QUALITIES[quality])
    flags = []
    if kind in (Type.Album, Type.Track, Type.Video):
        try:
            flags = TIDAL_API.getFlag(item, kind, short=False, separator="\n").split("\n")
        except Exception:
            flags = []
    if "Dolby Atmos" in flags and quality == audio_quality_label(AudioQuality.Normal):
        # The LOW rating on Atmos releases describes their stereo stream, not the Atmos mix.
        quality = ""
    # A quality such as Master can also appear as a flag; show each label once.
    return " · ".join(dict.fromkeys(part for part in (str(quality), *flags) if part))


def _item_identifier(item, kind: Type) -> str:
    if kind == Type.Playlist:
        return str(getattr(item, "uuid", "") or "")
    return str(getattr(item, "id", "") or "")


def to_search_item(kind: Type, item) -> SearchItem:
    return SearchItem(
        kind=kind,
        title=_item_title(item),
        artists=_artists_label(item),
        quality=_item_quality(item, kind),
        identifier=_item_identifier(item, kind),
        duration=_duration_label(getattr(item, "duration", 0)),
        source=item,
    )


def with_video_only(item: SearchItem, video_only: bool) -> SearchItem:
    return replace(item, video_only=video_only)


def format_byte_size(num) -> str:
    try:
        value = float(num)
    except (TypeError, ValueError):
        return "0 B"
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(value) < 1024.0 or unit == "TB":
            if unit == "B":
                return f"{int(value)} {unit}"
            return f"{value:.1f} {unit}"
        value /= 1024.0
    return f"{value:.1f} TB"


def format_duration_short(seconds) -> str:
    try:
        total = int(round(float(seconds)))
    except (TypeError, ValueError):
        return ""
    if total < 0:
        return ""
    if total < 60:
        return f"{total}s"
    minutes, secs = divmod(total, 60)
    if minutes < 60:
        return f"{minutes}m {secs}s" if secs else f"{minutes}m"
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h {minutes}m"


def format_queue_progress(snapshot: dict) -> str:
    snapshot = snapshot or {}
    count = int(snapshot.get("count") or 0)
    current = int(snapshot.get("current") or 0)
    completed = int(snapshot.get("completed") or 0)
    bytes_current = int(snapshot.get("bytes") or 0)
    bytes_total = int(snapshot.get("bytes_total") or 0)
    speed = float(snapshot.get("speed") or 0)
    eta = snapshot.get("eta")

    parts = []
    if count > 1:
        shown = current if current else min(completed + 1, count)
        parts.append(f"{shown}/{count}")
    elif bytes_total > 0:
        parts.append(f"{format_byte_size(bytes_current)}/{format_byte_size(bytes_total)}")
    if speed > 0:
        parts.append(f"{format_byte_size(speed)}/s")
    if eta is not None:
        label = format_duration_short(eta)
        if label:
            parts.append(label)
    return " · ".join(parts)


def queue_progress_percent(snapshot: dict) -> int:
    snapshot = snapshot or {}
    count = int(snapshot.get("count") or 0)
    completed = int(snapshot.get("completed") or 0)
    bytes_current = int(snapshot.get("bytes") or 0)
    bytes_total = int(snapshot.get("bytes_total") or 0)
    file_frac = snapshot.get('file_fraction', (bytes_current / bytes_total) if bytes_total > 0 else 0.0)
    if count > 1:
        value = ((completed + file_frac) / count) * 100.0
    elif bytes_total > 0:
        value = file_frac * 100.0
    else:
        return 0
    return int(max(0, min(99 if snapshot.get('active') else 100, value)))


class TidekeeperBackend:
    def __init__(self):
        self._download_active = False
        self.defer_session_revocation = None

    def initialize(self):
        configure_logging(PATHS.getLogPath())
        SETTINGS.read(PATHS.getProfilePath())
        TOKEN.read(PATHS.getTokenPath())
        if not apiKey.isItemValid(SETTINGS.apiKeyIndex):
            SETTINGS.apiKeyIndex = apiKey.getDefaultIndex()
            SETTINGS.save()
        TIDAL_API.apiKey = apiKey.getItem(SETTINGS.apiKeyIndex)
        TIDAL_API.clearSavedSessionIfClientChanged()
        self._sync_api_login_key_from_token()

    def load_queue(self):
        path = Path(PATHS.getConfigDirectory()) / '.tidekeeper-queue.json'
        try:
            rows = json.loads(path.read_text(encoding='utf-8'))
            if not isinstance(rows, list):
                return []
            items = []
            for row in rows:
                if not isinstance(row, dict):
                    continue
                try:
                    kind = Type[row['kind']]
                    status = row.get('status', 'Queued')
                    if status == 'Downloading':
                        status = 'Interrupted'
                    if status not in ('Queued', 'Interrupted', 'Done', 'Failed', 'Cancelled', 'Partial'):
                        status = 'Queued'
                    item = SearchItem(kind, str(row['title']), str(row.get('artists', '')),
                                      str(row.get('quality', '')), str(row['identifier']),
                                      str(row.get('duration', '')),
                                      str(row['source']) if kind == Type.Null else None,
                                      video_only=bool(row.get('video_only')), status=status)
                    item.actual_quality = str(row.get('actual_quality', ''))
                    item.status_detail = redact(row.get('status_detail') or '')[:2000]
                    item.failed_track_ids = _media_ids(row.get('failed_track_ids'))
                    item.failed_video_ids = _media_ids(row.get('failed_video_ids'))
                    item.failed_video_album_ids = _video_album_ids(
                        row.get('failed_video_album_ids'), item.failed_video_ids
                    )
                    item.retry_failed_media_only = bool(row.get('retry_failed_media_only')) and bool(
                        item.failed_track_ids or item.failed_video_ids
                    )
                    if status == 'Interrupted' and not item.status_detail:
                        item.status_detail = 'The previous run stopped before finishing. Resume to retry this item.'
                    items.append(item)
                except (KeyError, ValueError, TypeError):
                    continue
            return items
        except (OSError, ValueError):
            return []

    def save_queue(self, items):
        rows = [{'kind': item.kind.name, 'title': item.title, 'artists': item.artists,
                 'quality': item.quality, 'identifier': item.identifier, 'duration': item.duration,
                 'video_only': item.video_only, 'status': item.status,
                 'actual_quality': item.actual_quality,
                 'status_detail': redact(item.status_detail)[:2000],
                 'failed_track_ids': item.failed_track_ids,
                 'failed_video_ids': item.failed_video_ids,
                 'failed_video_album_ids': item.failed_video_album_ids,
                 'retry_failed_media_only': item.retry_failed_media_only,
                 'source': str(item.source) if item.kind == Type.Null else None} for item in items]
        _atomicWrite(str(Path(PATHS.getConfigDirectory()) / '.tidekeeper-queue.json'), json.dumps(rows))

    def _sync_api_login_key_from_token(self):
        TIDAL_API.key.userId = TOKEN.userid
        TIDAL_API.key.countryCode = TOKEN.countryCode
        TIDAL_API.key.accessToken = TOKEN.accessToken
        TIDAL_API.key.refreshToken = TOKEN.refreshToken

    def _save_api_login_key_to_token(self, expires_after: float | None = None):
        TIDAL_API.saveKeyToToken(expires_after)

    def _ensure_catalog_session(self):
        self._sync_api_login_key_from_token()
        if aigpy.string.isNull(TOKEN.accessToken):
            raise RuntimeError("Sign in before searching or downloading.")

        if TOKEN.expiresAfter and TOKEN.expiresAfter <= time.time() + 60:
            if loginByConfig():
                self._sync_api_login_key_from_token()
            else:
                raise RuntimeError("Saved login expired. Sign in again from Account.")

        if not aigpy.string.isNull(TIDAL_API.key.countryCode):
            return

        try:
            TIDAL_API.loginByAccessToken(TOKEN.accessToken, TOKEN.userid)
            self._save_api_login_key_to_token()
        except Exception:
            if not aigpy.string.isNull(TOKEN.refreshToken) and TIDAL_API.refreshAccessToken(TOKEN.refreshToken):
                self._save_api_login_key_to_token(TIDAL_API.keyExpiresAfter())

        self._sync_api_login_key_from_token()
        if aigpy.string.isNull(TIDAL_API.key.countryCode):
            raise RuntimeError(
                "Saved login is missing country data. Refresh the saved login or sign in again from Account."
            )

    def auth_status(self) -> AuthStatus:
        return AuthStatus(
            user_id=TOKEN.userid,
            country_code=TOKEN.countryCode,
            expires_after=TOKEN.expiresAfter or 0,
            has_token=not aigpy.string.isNull(TOKEN.accessToken),
        )

    def refresh_saved_login(self) -> AuthStatus:
        loginByConfig()
        self._sync_api_login_key_from_token()
        return self.auth_status()

    def start_device_login(self) -> AuthChallenge:
        url = TIDAL_API.getDeviceCode()
        return AuthChallenge(
            url=url,
            user_code=TIDAL_API.key.userCode,
            expires_in=int(TIDAL_API.key.authCheckTimeout),
            interval=int(TIDAL_API.key.authCheckInterval),
        )

    def poll_device_login(self) -> AuthStatus:
        generation = TIDAL_API._deviceLoginGeneration
        if not TIDAL_API.checkAuthStatus():
            return replace(self.auth_status(), fresh_login=False,
                           poll_interval=int(TIDAL_API.key.authCheckInterval or 5))
        with TIDAL_API._authStateLock:
            if generation != TIDAL_API._deviceLoginGeneration:
                return replace(self.auth_status(), fresh_login=False)
            self._save_api_login_key_to_token(TIDAL_API.keyExpiresAfter())
        return replace(self.auth_status(), fresh_login=True)

    def cancel_device_login(self):
        TIDAL_API.cancelDeviceLogin()

    def logout(self) -> AuthStatus:
        logout(revoke=self.defer_session_revocation)
        return self.auth_status()

    def revoke_session(self, access_token):
        return TIDAL_API.revokeSession(access_token)

    def search(self, text: str, kind: Type) -> List[SearchItem]:
        text = text.strip()
        if not text:
            return []

        # Only a list file is a direct input; a folder or bare word is a search.
        if os.path.isfile(text):
            return [self.direct_item(text)]

        self._ensure_catalog_session()
        parsed_kind, item_id = TIDAL_API.parseUrl(text)
        if parsed_kind != Type.Null or text.lower().startswith(('http://', 'https://')):
            if parsed_kind == Type.Null:
                raise ValueError('Enter a valid TIDAL catalog URL.')
            item = TIDAL_API.getTypeData(item_id, parsed_kind)
            return [to_search_item(parsed_kind, item)] if item else []

        if kind == Type.Album:
            raw_items = TIDAL_API.searchAlbumsForQuery(text, includeEP=SETTINGS.includeEP)
            return [to_search_item(Type.Album, item) for item in raw_items]

        result = TIDAL_API.searchAll(text, kind)
        if kind == Type.Null:
            items = []
            artists = TIDAL_API.getSearchResultItems(result, Type.Artist)
            for result_kind in (Type.Artist, Type.Album, Type.Track, Type.Playlist, Type.Video):
                raw_items = TIDAL_API.getSearchResultItems(result, result_kind)
                if result_kind == Type.Album:
                    raw_items = TIDAL_API.mergeMatchingArtistAlbums(
                        text,
                        raw_items,
                        artists,
                        includeEP=SETTINGS.includeEP,
                    )
                    raw_items = TIDAL_API.preferAtmosSearchAlbums(raw_items)
                items.extend(to_search_item(result_kind, item) for item in raw_items)
            return items
        raw_items = TIDAL_API.getSearchResultItems(result, kind)
        return [to_search_item(kind, item) for item in raw_items]

    def artist_tracks(self, artist: SearchItem) -> List[SearchItem]:
        self._ensure_catalog_session()
        artist_id = getattr(artist.source, "id", None) or artist.identifier
        if artist_id is None or str(artist_id).strip() == "":
            raise RuntimeError("Artist ID is missing.")

        albums = TIDAL_API.getArtistAlbums(artist_id, includeEP=SETTINGS.includeEP)
        seen_albums = set()
        seen_tracks = set()
        tracks = []
        for album in albums:
            album_id = getattr(album, "id", None)
            if album_id is None or str(album_id).strip() == "" or album_id in seen_albums:
                continue
            seen_albums.add(album_id)
            album_tracks, _ = TIDAL_API.getItems(album_id, Type.Album)
            for track in album_tracks:
                track_id = getattr(track, "id", None)
                if track_id is None or str(track_id).strip() == "" or track_id in seen_tracks:
                    continue
                seen_tracks.add(track_id)
                tracks.append(to_search_item(Type.Track, track))
        return tracks

    def artist_videos(self, artist: SearchItem) -> List[SearchItem]:
        self._ensure_catalog_session()
        artist_id = getattr(artist.source, "id", None) or artist.identifier
        if artist_id is None or str(artist_id).strip() == "":
            raise RuntimeError("Artist ID is missing.")

        seen_videos = set()
        videos = []
        for video in TIDAL_API.getArtistVideos(artist_id):
            video_id = getattr(video, "id", None)
            if video_id is None or str(video_id).strip() == "" or video_id in seen_videos:
                continue
            seen_videos.add(video_id)
            videos.append(to_search_item(Type.Video, video))
        return videos

    def direct_item(self, text: str) -> SearchItem:
        label = os.path.basename(text) if os.path.isfile(text) else text
        return SearchItem(Type.Null, label, "", "Direct", text, "", text)

    def download(self, item: SearchItem, log: LogCallback = None, progress=None):
        self._download_active = True
        collection = item.kind in (Type.Artist, Type.Album)
        retry_only = collection and item.retry_failed_media_only and bool(
            item.failed_track_ids or item.failed_video_ids
        )
        if item.kind == Type.Artist and not item.video_only and any(
            not item.failed_video_album_ids.get(identifier) for identifier in item.failed_video_ids
        ):
            # Older queues did not retain which albums contained each failed video.
            retry_only = False
        failed_log = Path(downloadRoot()) / FAILED_TRACKS_FILE
        try:
            log_offset = failed_log.stat().st_size
        except OSError:
            log_offset = 0
        completed = False
        retry_failures = ([], [], {})
        try:
            with job_context(log, getattr(progress, 'cancel_event', None), getattr(progress, 'note_warning', None)):
                self._ensure_catalog_session()
                kwargs = {"progress": progress} if progress is not None else {}
                if retry_only:
                    ok, retry_failures = self._retry_failed_media(item, progress, log)
                elif item.kind == Type.Null:
                    ok = start(str(item.source), item.video_only, **kwargs)
                else:
                    if item.source is None:
                        item.source = TIDAL_API.getTypeData(item.identifier, item.kind)
                    ok = start_type(item.kind, item.source, item.video_only, **kwargs)
                completed = True
        finally:
            self._download_active = False
            if completed:
                tracks = list(getattr(progress, 'failed_track_ids', ())) if not ok else []
                videos = list(getattr(progress, 'failed_video_ids', ())) if not ok else []
                video_albums = getattr(progress, 'failed_video_album_ids', {}) if not ok else {}
                if not ok and retry_only:
                    tracks.extend(retry_failures[0])
                    videos.extend(retry_failures[1])
                    video_albums = retry_failures[2]
                elif not ok and not tracks and not videos:
                    tracks.extend(_failed_tracks_since(failed_log, log_offset))
                item.failed_track_ids = _media_ids(tracks)
                item.failed_video_ids = _media_ids(videos)
                item.failed_video_album_ids = _video_album_ids(video_albums, item.failed_video_ids)
                item.retry_failed_media_only = bool(collection and not ok and
                                                    (item.failed_track_ids or item.failed_video_ids))
            elif not retry_only:
                # An exception or cancellation can leave collection entries unattempted.
                item.retry_failed_media_only = False
        if not ok:
            raise RuntimeError(f"Download failed for {item.title}")

    def _retry_failed_media(self, item, progress, log):
        entries = [(Type.Track, track_id, None) for track_id in item.failed_track_ids]
        for video_id in item.failed_video_ids:
            album_ids = item.failed_video_album_ids.get(video_id) or [
                item.identifier if item.kind == Type.Album else None
            ]
            entries.extend((Type.Video, video_id, album_id) for album_id in album_ids)
        failed_tracks, failed_videos = [], []
        failed_video_albums = {}
        albums = {}
        if progress is not None:
            progress.begin_collection(len(entries))
        for index, (kind, identifier, album_id) in enumerate(entries, 1):
            check_cancelled()
            if progress is not None:
                progress.begin_entry(index, len(entries), identifier)
            try:
                source = TIDAL_API.getTypeData(identifier, kind)
                if source is None:
                    raise RuntimeError(f"{kind.name} {identifier} is no longer available")
                entry_progress = progress.for_entry(index) if progress is not None else None
                album = None
                if kind == Type.Track:
                    album_id = getattr(getattr(source, 'album', None), 'id', None)
                    if album_id is None and item.kind == Type.Album:
                        album_id = item.identifier
                if album_id is not None:
                    album_key = str(album_id)
                    if album_key not in albums:
                        albums[album_key] = TIDAL_API.getAlbum(album_id)
                    album = albums[album_key]
                    if album is None:
                        raise RuntimeError(f"Album {album_id} is no longer available")
                if kind == Type.Video:
                    ok, _ = downloadVideo(source, album, userProgress=entry_progress)
                else:
                    ok, _ = downloadTrack(source, album, userProgress=entry_progress)
            except DownloadCancelled:
                raise
            except Exception as error:
                ok = False
                if log is not None:
                    log(redact(f"Failed {kind.name.lower()} {identifier}: {error}\n"))
            if progress is not None:
                progress.finish_entry(index, len(entries), ok)
            if not ok:
                (failed_tracks if kind == Type.Track else failed_videos).append(identifier)
                if kind == Type.Video and album_id is not None:
                    failed_video_albums.setdefault(identifier, []).append(str(album_id))
        return not (failed_tracks or failed_videos), (failed_tracks, failed_videos, failed_video_albums)

    def apply_download_settings(self, values: dict):
        if values.get('apiKeyIndex') != SETTINGS.apiKeyIndex:
            raise ValueError('Save the changed TIDAL client and sign in again before downloading.')
        if self._download_active:
            raise RuntimeError('Wait for the active download to finish before changing settings.')
        return self.apply_runtime_settings(values)

    def apply_runtime_settings(self, values: dict):
        """Apply quality/download options in memory. Download starts must not persist or logout."""
        selected = AudioQuality[values['audioQuality']]
        audio_priority = SETTINGS.getAudioQualityPriority(values.get("audioQualityPriority", []))
        if audio_priority:
            audio_priority = [selected] + [quality for quality in audio_priority if quality != selected]
        download_path = str(values.get("downloadPath") or "").strip()
        if not download_path:
            download_path = SETTINGS.downloadPath or "./download/"
        SETTINGS.downloadPath = download_path
        SETTINGS.audioQuality = selected
        SETTINGS.audioQualityPriority = audio_priority
        SETTINGS.videoQuality = VideoQuality[values["videoQuality"]]
        SETTINGS.checkExist = values["checkExist"]
        SETTINGS.includeEP = values["includeEP"]
        SETTINGS.saveCovers = values["saveCovers"]
        SETTINGS.lyricFile = values["lyricFile"]
        SETTINGS.saveAlbumInfo = values["saveAlbumInfo"]
        SETTINGS.downloadVideos = values["downloadVideos"]
        SETTINGS.multiThread = values["multiThread"]
        SETTINGS.concurrentTracks = min(8, max(1, int(values.get("concurrentTracks", 3))))
        SETTINGS.segmentsPerTrack = min(8, max(1, int(values.get("segmentsPerTrack", 4))))
        SETTINGS.downloadDelay = values["downloadDelay"]
        interval = float(values.get("requestIntervalSeconds", 1.0) or 0.0)
        SETTINGS.requestIntervalSeconds = min(300.0, max(0.0, interval)) if math.isfinite(interval) else 0.0
        SETTINGS.adaptiveRateLimit = values.get("adaptiveRateLimit", True)
        SETTINGS.saveAsFlac = values.get("saveAsFlac", False)
        SETTINGS.saveReceipts = values.get("saveReceipts", True)
        SETTINGS.checkForUpdates = values.get("checkForUpdates", True)
        SETTINGS.usePlaylistFolder = values["usePlaylistFolder"]
        SETTINGS.showProgress = values["showProgress"]
        SETTINGS.showTrackInfo = values["showTrackInfo"]
        SETTINGS.language = values["language"]
        SETTINGS.albumFolderFormat = values["albumFolderFormat"]
        SETTINGS.playlistFolderFormat = values["playlistFolderFormat"]
        SETTINGS.trackFileFormat = values["trackFileFormat"]
        SETTINGS.videoFileFormat = values["videoFileFormat"]
        LANG.setLang(SETTINGS.language)
        syncPlaybackRateLimiter()
        return {"reauth_required": False}

    def save_settings(self, values: dict):
        if self._download_active:
            raise RuntimeError('Wait for the active download to finish before changing settings.')
        previous_api_key_index = SETTINGS.apiKeyIndex
        previous_settings = copy.deepcopy(SETTINGS.__dict__)
        try:
            self.apply_runtime_settings(values)
            SETTINGS.apiKeyIndex = values["apiKeyIndex"]
            SETTINGS.save()
        except Exception:
            SETTINGS.__dict__.clear()
            SETTINGS.__dict__.update(previous_settings)
            LANG.setLang(SETTINGS.language)
            syncPlaybackRateLimiter()
            raise
        if SETTINGS.apiKeyIndex != previous_api_key_index:
            # Tokens are bound to the client id. Applying a new key to an old
            # token produces 4022 errors on the next search/download.
            self.logout()
            TIDAL_API.apiKey = apiKey.getItem(SETTINGS.apiKeyIndex)
            return {"reauth_required": True}
        return {"reauth_required": False}

    def open_download_folder(self, path: str = "") -> str:
        return openPath(path or SETTINGS.downloadPath)

    def reload_settings(self):
        if self._download_active:
            raise RuntimeError('Wait for the active download to finish before changing settings.')
        previous_client = SETTINGS.apiKeyIndex
        SETTINGS.read(PATHS.getProfilePath())
        if not apiKey.isItemValid(SETTINGS.apiKeyIndex):
            SETTINGS.apiKeyIndex = apiKey.getDefaultIndex()
        changed_client = SETTINGS.apiKeyIndex != previous_client
        if changed_client:
            self.logout()
        TIDAL_API.apiKey = apiKey.getItem(SETTINGS.apiKeyIndex)
        return {"reauth_required": changed_client}

    def api_clients(self):
        return [
            {
                "index": item["index"],
                "platform": item.get("platform", ""),
                "formats": item.get("formats", ""),
            }
            for item in apiKey.getItems()
        ]

    def language_choices(self):
        return LANG.choices()

    def login_by_access_token(self, access_token: str, refresh_token: str = "") -> AuthStatus:
        access_token = access_token.strip()
        if not access_token:
            raise ValueError("Access token is required.")

        generation = TIDAL_API._sessionGeneration
        TIDAL_API.loginByAccessToken(access_token, TOKEN.userid)
        with TIDAL_API._authStateLock:
            if generation != TIDAL_API._sessionGeneration:
                raise RuntimeError('Login cancelled.')
            TIDAL_API.key.refreshToken = refresh_token.strip() or None
            self._save_api_login_key_to_token(0)
        return self.auth_status()

    def run_doctor(self) -> str:
        output = []
        with job_context(output.append):
            runDoctor()
        return ''.join(output)

    def update_kind(self) -> str:
        return updater.install_kind()

    def known_update(self):
        return updater.known_release()

    def last_update_check(self) -> float:
        return updater.last_checked()

    def update_check_due(self) -> bool:
        return updater.check_due()

    def check_for_update(self):
        return updater.check()

    def prepare_update(self, release, progress):
        """Download, verify and test a standalone update without installing it."""
        return updater.prepare(release, progress)

    def install_with_pip(self, release) -> str:
        result = updater.pip_update(True, release.version, "tidal_dl.gui_app")
        lines = ["Command: " + " ".join(result.command)] if result.command else []
        output = "\n".join([*lines, result.output.strip(), result.message]).strip()
        if not result.ok:
            raise RuntimeError(output)
        return output

    def restart_into_update(self, staged):
        """Put a downloaded update in place, if there is one, and open the new version."""
        if staged is not None:
            staged.install()
        try:
            return updater.Handover(updater.restart_command(), staged.undo if staged is not None else None)
        except OSError:
            if staged is not None:
                staged.undo()
            raise

    def version(self) -> str:
        return updater.current_version()

    def supporters(self) -> List[str]:
        return load_supporters()


class DemoBackend(TidekeeperBackend):
    def cancel_device_login(self):
        pass

    def supporters(self) -> List[str]:
        return bundled_supporters()

    def reload_settings(self):
        SETTINGS.__dict__.clear()
        SETTINGS.__dict__.update(copy.deepcopy(self._saved_settings))
        LANG.setLang(SETTINGS.language)
        syncPlaybackRateLimiter()
        return {"reauth_required": False}

    def load_queue(self):
        return []

    def save_queue(self, items):
        pass

    def initialize(self):
        SETTINGS.downloadPath = "/Music/Tidekeeper"
        from ..settings import getDefaultAudioQualityPriority

        SETTINGS.audioQuality = AudioQuality.Max
        SETTINGS.audioQualityPriority = getDefaultAudioQualityPriority()
        SETTINGS.videoQuality = VideoQuality.P1080
        SETTINGS.checkExist = True
        SETTINGS.includeEP = True
        SETTINGS.saveCovers = True
        SETTINGS.lyricFile = True
        SETTINGS.saveAlbumInfo = False
        SETTINGS.downloadVideos = False
        SETTINGS.multiThread = False
        SETTINGS.downloadDelay = True
        SETTINGS.requestIntervalSeconds = 3.0
        SETTINGS.adaptiveRateLimit = True
        SETTINGS.saveAsFlac = False
        SETTINGS.saveReceipts = True
        SETTINGS.usePlaylistFolder = True
        self._saved_settings = copy.deepcopy(SETTINGS.__dict__)

    def auth_status(self) -> AuthStatus:
        return AuthStatus("demo-user", "US", time.time() + 7200, True)

    def refresh_saved_login(self) -> AuthStatus:
        return self.auth_status()

    def start_device_login(self) -> AuthChallenge:
        return AuthChallenge("https://login.tidal.com/DEMO-CODE", "DEMO-CODE", 600, 2)

    def poll_device_login(self) -> AuthStatus:
        return replace(self.auth_status(), fresh_login=True)

    def logout(self) -> AuthStatus:
        return AuthStatus(None, None, 0, False)

    def search(self, text: str, kind: Type) -> List[SearchItem]:
        artist = SimpleNamespace(name="The Midnight")
        album = SimpleNamespace(id=101, title="Endless Summer")
        titles = [
            "Sunset",
            "Days of Thunder",
            "Gloria",
            "Los Angeles",
            "Vampires",
            "Jason",
            "Crystalline",
            "Deep Blue",
            "America Online",
            "The Comeback Kid",
            "Synthetic",
            "River of Darkness",
        ]
        qualities = ["HI_RES_LOSSLESS", "LOSSLESS", "HIGH", "LOW"]
        samples = []
        for index in range(72):
            title = titles[index % len(titles)]
            samples.append(
                SimpleNamespace(
                    id=70973230 + index,
                    title=f"{title} {index + 1:02d}",
                    artists=[artist],
                    artist=artist,
                    album=album,
                    duration=220 + (index * 17) % 180,
                    audioQuality=qualities[index % len(qualities)],
                )
            )
        return [to_search_item(Type.Track if kind == Type.Null else kind, item) for item in samples]

    def artist_tracks(self, artist: SearchItem) -> List[SearchItem]:
        return self.search(artist.title, Type.Track)

    def artist_videos(self, artist: SearchItem) -> List[SearchItem]:
        source_artist = getattr(artist, "source", None)
        if getattr(source_artist, "name", None):
            demo_artist = source_artist
        else:
            demo_artist = SimpleNamespace(id=artist.identifier or 99, name=artist.title or "The Midnight")

        videos = []
        for index, title in enumerate(("Los Angeles", "Sunset", "Vampires", "Deep Blue", "America Online"), 1):
            videos.append(
                SimpleNamespace(
                    id=880000 + index,
                    title=f"{title} video",
                    artists=[demo_artist],
                    artist=demo_artist,
                    album=SimpleNamespace(id=101, title="Video Collection"),
                    duration=180 + index * 15,
                    quality="HIGH",
                    trackNumber=index,
                    releaseDate="2026-01-01",
                    explicit=False,
                )
            )
        return [to_search_item(Type.Video, item) for item in videos]

    def direct_item(self, text: str) -> SearchItem:
        return SearchItem(Type.Null, text, "", "Direct", text, "", text)

    def download(self, item: SearchItem, log: LogCallback = None, progress=None):
        if progress is not None:
            progress.begin_collection(1)
            progress.begin_entry(1, 1, item.title)
            progress.setMaxNum(1)
            progress.addCurNum(1)
            progress.finish_entry(1, 1, True)
        if log:
            log(f"Queued {item.title}\n")
            if item.video_only:
                log("Videos-only mode enabled\n")
            log("Resolved stream metadata\n")
            log("Demo download completed\n")

    def save_settings(self, values: dict):
        result = self.apply_runtime_settings(values)
        SETTINGS.apiKeyIndex = values['apiKeyIndex']
        self._saved_settings = copy.deepcopy(SETTINGS.__dict__)
        return result

    def open_download_folder(self, path: str = "") -> str:
        return path or SETTINGS.downloadPath

    def login_by_access_token(self, access_token: str, refresh_token: str = "") -> AuthStatus:
        return self.auth_status()

    def run_doctor(self) -> str:
        return (
            "Tidekeeper doctor\n"
            "[OK] Download path - /Music/Tidekeeper\n"
            f"[OK] TIDAL client - {apiKey.getItem(SETTINGS.apiKeyIndex)['platform']}\n"
            "[OK] ffmpeg - /usr/bin/ffmpeg\n"
            "[OK] Token - valid for country US\n"
            "[SUCCESS] Doctor finished.\n"
        )

    # A pretend update, so the whole flow can be tried without changing anything.
    def update_kind(self) -> str:
        return "standalone"

    def known_update(self):
        return None

    def last_update_check(self) -> float:
        return 0.0

    def update_check_due(self) -> bool:
        return False

    def check_for_update(self):
        sleep(0.6)
        return updater.Release("2099.1.1.0", "• This is a pretend update for trying things out.\n"
                                             "• Nothing is downloaded or changed.")

    def prepare_update(self, release, progress):
        for done in range(0, 101, 2):
            progress(done * 470_000, 47_000_000)
            sleep(0.04)
        sleep(0.6)
        return None

    def restart_into_update(self, staged):
        return updater.Handover(updater.restart_command())
