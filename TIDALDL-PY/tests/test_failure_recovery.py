"""Failures that should not cost more than the item they belong to."""

import socket
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from mutagen.flac import FLAC

import tidal_dl
from tidal_dl import download, events, network_policy, runtime
from tidal_dl.model import Album, Artist, Track
from tidal_dl.settings import SETTINGS
from tidal_dl.tidal import TIDAL_API, TidalApiError

from fixtures import SILENT_FLAC


class ArtistDownloadTests(unittest.TestCase):
    def _start(self, error):
        attempted = []

        def start_album(album, **kwargs):
            attempted.append(album.id)
            if album.id == 2:
                raise error
            return True

        albums = [SimpleNamespace(id=number, title=f'Album {number}') for number in (1, 2, 3)]
        with mock.patch.object(TIDAL_API, 'getArtistAlbums', return_value=albums), \
                mock.patch.object(events, 'start_album', start_album), \
                mock.patch.object(events, '_preferAtmosAlbums', side_effect=lambda items: items), \
                mock.patch.object(events, 'Printf'), \
                self.assertRaises(Exception) as raised:
            events.start_artist(SimpleNamespace(id=9))
        return attempted, raised.exception

    def test_one_broken_album_does_not_stop_the_rest(self):
        attempted, error = self._start(TidalApiError('unavailable', 404))
        self.assertEqual(attempted, [1, 2, 3])
        # Still an error, so the desktop app retries the whole artist.
        self.assertIn('1 of 3 albums', str(error))

    def test_login_and_rate_limit_errors_stop_at_once(self):
        for status in (401, 429):
            with self.subTest(status=status):
                attempted, error = self._start(TidalApiError('stop', status))
                self.assertEqual(attempted, [1, 2])
                self.assertEqual(error.statusCode, status)


class HostLookupTests(unittest.TestCase):
    def test_brief_dns_failure_is_retried(self):
        answers = [socket.gaierror(-3, 'Temporary failure in name resolution'),
                   [(socket.AF_INET, socket.SOCK_STREAM, 6, '', ('8.8.8.8', 0))]]
        response = mock.Mock(status_code=200, headers={})
        with mock.patch.dict(network_policy._dns_cache, clear=True), \
                mock.patch.object(network_policy.socket, 'getaddrinfo', side_effect=answers), \
                mock.patch.object(download, '_httpSession') as session, \
                mock.patch.object(download, 'cancellable_sleep') as sleep:
            session.return_value.request.return_value = response
            self.assertIs(download._httpRequest('GET', 'https://cdn.example.com/a'), response)
        sleep.assert_called_once()

    def test_private_addresses_are_still_refused_without_retry(self):
        with mock.patch.object(download, 'cancellable_sleep') as sleep, \
                self.assertRaises(network_policy.UnsafeMediaUrl):
            download._httpRequest('GET', 'https://127.0.0.1/a')
        sleep.assert_not_called()


class MissingAlbumTagTests(unittest.TestCase):
    def test_track_is_tagged_when_the_album_lookup_failed(self):
        track = Track()
        track.title, track.trackNumber, track.volumeNumber = 'Song', 3, 1
        artist = Artist()
        artist.name = 'Singer'
        track.artists = [artist]
        track.album = Album()
        track.album.title = 'Record'
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'song.flac'
            path.write_bytes(SILENT_FLAC)
            download._setMetaData(track, None, str(path), None, '')
            tags = FLAC(path)
        self.assertEqual((tags['title'], tags['album'], tags['artist']), (['Song'], ['Record'], ['Singer']))


class InterruptTests(unittest.TestCase):
    def test_ctrl_c_stops_queued_and_running_parallel_tracks(self):
        started = []
        both_running = threading.Event()

        def download_track(item, *args, **kwargs):
            started.append(item.id)
            if len(started) == 2:
                both_running.set()
            for _ in range(500):
                runtime.sleep(0.02)
            return True, ''

        def interrupted(futures):
            both_running.wait(5)
            raise KeyboardInterrupt

        tracks = [SimpleNamespace(id=number, title='') for number in range(10)]
        with mock.patch.object(SETTINGS, 'multiThread', True, create=True), \
                mock.patch.object(SETTINGS, 'concurrentTracks', 2, create=True), \
                mock.patch.object(download, 'downloadTrack', download_track), \
                mock.patch.object(download, 'as_completed', interrupted), \
                mock.patch.object(tidal_dl, 'Printf'), \
                mock.patch.object(tidal_dl, '_main',
                                  lambda: download.downloadTracks(tracks, SimpleNamespace(id=1))):
            self.assertEqual(tidal_dl.main(), 130)
        self.assertEqual(len(started), 2)


if __name__ == '__main__':
    unittest.main()
