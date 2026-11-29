import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import MagicMock, Mock, patch

from PIL import Image

import artwork_providers as providers
import fix_album_art as cli
import flac_artwork as flac


def image(size=(400, 400), color='navy'):
    data = io.BytesIO()
    Image.new('RGB', size, color).save(data, 'PNG')
    return data.getvalue()


def audio_fixture(path):
    subprocess.run(['flac', '--silent', '--force-raw-format', '--endian=little',
                    '--sign=signed', '--channels=1', '--bps=16', '--sample-rate=8000',
                    '-o', str(path), '-'], input=b'\x01\x00' * 8000, check=True)


class MatchingTests(unittest.TestCase):
    def test_handoff_isrc_examples(self):
        cases = [
            ('Mood (Remix)', '24kGoldn', 'Mood (Remix) - Single', 'USQX92004563',
             'Kadraj', 'Clemency', False),
            ('Teeth', '5 Seconds of Summer', '13 Reasons Why (Season 3)', 'USUG11902528',
             'Teeth', 'CALM', False),
            ("World’s Smallest Violin", 'AJR', 'OK ORCHESTRA', 'QMRSZ2003324',
             "World's Smallest Violin", 'OK ORCHESTRA', True),
            ('The River', 'AURORA', 'A Different Kind of Human (Step 2)', 'GBUM71901087',
             'The River', 'Apple Tree (Georgia Remix)', False),
            ('Friend of the Devil', 'Adam Jensen', 'Friend of the Devil - Single', 'TCAEI1947368',
             'Friend of the Devil', 'Friend of the Devil', True),
        ]
        for title, artist, album, isrc, remote_title, remote_album, accepted in cases:
            with self.subTest(title=title):
                local = dict(title=title, artist=artist, album=album, duration=180, isrc=isrc)
                catalog = providers.Catalog(Mock())
                catalog.http.json.return_value = dict(id=7, title=remote_title,
                    artist={'name': artist}, album={'id': 3, 'title': remote_album},
                    duration=180, isrc=isrc)
                remote = catalog.deezer_isrc(local)
                self.assertEqual(not providers.reasons(local, remote), accepted)

    def test_version_and_release_constraints(self):
        local = dict(title='Cut (Live)', artist='Band', album='Album (Deluxe)', duration=180,
                     upc='00602508100499', track=1, tracks=18)
        remote = dict(local, upc='602508100499', release_id='1')
        self.assertEqual(providers.reasons(local, remote), [])
        for key, wrong in [('title', 'Cut'), ('album', 'Album'), ('duration', 175),
                           ('track', 2), ('tracks', 10), ('upc', '886449161331')]:
            self.assertTrue(providers.reasons(local, dict(remote, **{key: wrong})), key)
        self.assertTrue(providers.reasons(local, dict(remote, upc=''), exact=True))
        self.assertEqual(providers.reasons(dict(local, album='Album (Step 2)'),
                         dict(remote, album='Album (Step II)')), [])
        self.assertTrue(providers.reasons(dict(local, album='Album (Step 2)'),
                        dict(remote, album='Album (Step II)', upc='')))
        self.assertTrue(providers.reasons(dict(local, upc='', mb_release_id='tagged'),
                        dict(remote, upc=''), exact=True))
        self.assertEqual(providers.deezer_track({'title': 'Alive', 'title_version': '(Live)'})['title'],
                         'Alive (Live)')

    def test_upc_lookup_confirms_track_membership_and_compilation(self):
        local = dict(title='Teeth', artist='5 Seconds of Summer', album='13 Reasons Why (Season 3)',
                     albumartist='5 Seconds of Summer, YUNGBLUD & Alexander 23', track=1, tracks=18,
                     duration=204, upc='00602508100499', isrc='USUG11902528')
        http = Mock()
        http.preview.return_value = {'sha256': 'cover'}
        http.json.side_effect = [
            dict(id=108292612, title=local['album'], upc='602508100499', nb_tracks=18,
                 artist={'name': local['artist']},
                 tracks={'data': [{'id': 737208652, 'title': 'Teeth'}] + [{'title': 'Other'}] * 17},
                 cover_xl='https://cdn-images.dzcdn.net/images/cover/mock/1000.jpg'),
            dict(id=737208652, title='Teeth', artist={'name': local['artist']},
                   album={'id': 108292612}, track_position=1,
                   duration=204, isrc=local['isrc']),
        ]
        candidates, errors = providers.Catalog(http).lookup(local)
        self.assertEqual(errors, [])
        self.assertEqual(len(candidates), 1)
        self.assertEqual(candidates[0]['reasons'], [])
        self.assertTrue(candidates[0]['cover'])
        self.assertEqual(http.json.call_args_list[0].args[0],
                         'https://api.deezer.com/album/upc:602508100499')

    def test_search_404_is_api_error_and_unexpected_json_is_not_cached(self):
        with tempfile.TemporaryDirectory() as d:
            http = providers.HTTP(Path(d))
            missing = MagicMock(status_code=404, is_redirect=False, headers={})
            missing.__enter__.return_value = missing
            with patch.object(http.session, 'get', return_value=missing):
                with self.assertRaisesRegex(providers.APIError, 'HTTP 404'):
                    http.json('https://api.deezer.com/search', q='query')
            with patch.object(http, 'fetch', side_effect=[b'{}', b'{"data": []}']) as fetch:
                with self.assertRaisesRegex(providers.APIError, 'missing data'):
                    http.json('https://api.deezer.com/search', q='query')
                self.assertEqual(http.json('https://api.deezer.com/search', q='query'), {'data': []})
                self.assertEqual(fetch.call_count, 2)

    def test_distinct_release_covers_are_ambiguous(self):
        a = dict(cover={'sha256': 'a'}, release_id='1')
        b = dict(cover={'sha256': 'b'}, release_id='2')
        self.assertEqual(providers.result([a, b], []), ('ambiguous', None))
        self.assertEqual(providers.result([a, dict(b, cover=a['cover'])], [])[0], 'matched')
        self.assertEqual(providers.result([], [{'error': '429'}])[0], 'api_error')

    def test_rate_limit_retries_then_caches_success(self):
        with tempfile.TemporaryDirectory() as d:
            http = providers.HTTP(Path(d), 0)
            limited = MagicMock(status_code=429, is_redirect=False, headers={'Retry-After': '2'})
            ok = MagicMock(status_code=200, is_redirect=False, headers={})
            for response in (limited, ok):
                response.__enter__.return_value = response
            ok.iter_content.return_value = iter([b'{"id": 3}'])
            with patch.object(http.session, 'get', side_effect=[limited, ok]) as get, \
                    patch('artwork_providers.time.sleep') as sleep:
                url = 'https://api.deezer.com/album/3'
                self.assertEqual(http.json(url), {'id': 3})
                self.assertEqual(http.json(url), {'id': 3})
                self.assertEqual(get.call_count, 2)
                sleep.assert_any_call(2)


class FileTests(unittest.TestCase):
    def test_images_and_hosts(self):
        for bad in (b'not an image', image((100, 100)), image((300, 5000))):
            with self.assertRaises(ValueError):
                flac.prepare_image(bad)
        normalized, width, height = flac.prepare_image(image((1200, 1200)))
        self.assertEqual((width, height), (1000, 1000))
        self.assertTrue(normalized.startswith(b'\xff\xd8'))
        self.assertEqual(flac.prepare_image(normalized)[1:], (1000, 1000))
        for url in ('http://cdn-images.dzcdn.net/a', 'https://cdn-images.dzcdn.net.evil.test/a',
                    'https://evil.test/a', 'https://evil.test@cdn-images.dzcdn.net/a'):
            with self.assertRaises(ValueError):
                providers.check_url(url, image=True)

    def test_write_rollback_preserves_native_blocks_and_audio(self):
        with tempfile.TemporaryDirectory() as d:
            work = Path(d)
            root = work / 'music'
            root.mkdir()
            f = root / 'track.flac'
            audio_fixture(f)
            m = flac.FLAC(f)
            m['TITLE'] = 'Track'
            m['LYRICS'] = 'line one\nline two'
            covers = [flac.make_picture(*flac.prepare_image(image(color=color)))
                      for color in ('red', 'green')]
            for kind, cover in zip((0, 4), covers):
                cover.type = kind
                m.add_picture(cover)
            m.save()
            f.chmod(0o640)
            before = f.read_bytes()
            original = flac.fingerprint(f)
            new = flac.make_picture(*flac.prepare_image(image()))
            record = flac.replace_cover(f, root, work / 'backups', original, new, True)
            self.assertEqual(f.stat().st_mode & 0o777, 0o640)
            self.assertEqual([(p.type, p.data) for p in flac.FLAC(f).pictures],
                             [(4, covers[1].data), (3, new.data)])
            self.assertEqual(flac.FLAC(f)['LYRICS'], ['line one\nline two'])
            self.assertEqual(flac.native_content(f, {3}), flac.native_content(Path(record['backup']), {0}))
            subprocess.run(['flac', '--silent', '--test', str(f)], check=True)
            flac.restore(f, root, record)
            self.assertEqual(f.read_bytes(), before)
            self.assertEqual(f.stat().st_mode & 0o777, 0o640)
            with self.assertRaises(ValueError):
                flac.replace_cover(f, root, work / 'backups', original, new, True)
            f.chmod(0o600)
            os.setxattr(f, 'user.test', b'latest')
            new_record = flac.replace_cover(f, root, work / 'backups', flac.fingerprint(f), new, True)
            self.assertNotEqual(record['backup'], new_record['backup'])
            flac.restore(f, root, new_record)
            self.assertEqual(f.stat().st_mode & 0o777, 0o600)
            self.assertEqual(os.getxattr(f, 'user.test'), b'latest')

    def test_cli_approval_cache_hash_and_rollback(self):
        with tempfile.TemporaryDirectory() as d:
            work = Path(d)
            root = work / 'music'
            root.mkdir()
            f = root / 'track.flac'
            audio_fixture(f)
            metadata = flac.FLAC(f)
            metadata['title'], metadata['artist'], metadata['album'] = 'Track', 'Artist', 'Release'
            metadata.save()
            before = f.read_bytes()
            targets = work / 'targets.txt'
            targets.write_text(f'{f}\n')
            report = work / 'pilot.json'
            cache = work / 'cache'
            args = ['--root', str(root), '--list', str(targets), '--report', str(report), '--cache', str(cache)]
            apply = ['--apply', '--confirm-write', '--backups', str(work / 'backups')]
            with patch('artwork_providers.Catalog.lookup', return_value=([], [])):
                self.assertEqual(cli.main(args), 0)
            self.assertEqual(cli.main(args + apply), 0)
            self.assertEqual(f.read_bytes(), before)
            source = work / 'cover.png'
            source.write_bytes(image())
            self.assertEqual(cli.main(args + ['--manual', '1', '--image', str(source),
                                             '--evidence', 'Front cover from the labeled release']), 0)
            row = cli.report_data(report)['rows'][0]
            c = row['candidates'][0]
            self.assertNotIn('approval', row)
            digest = c['cover']['sha256']
            approve = ['--approve', '1', '--candidate', c['id'], '--image-sha', digest]
            self.assertEqual(cli.main(args + approve), 0)
            with self.assertRaises(SystemExit):
                cli.main(args + ['--apply', '--backups', str(work / 'backups')])
            cached = cache / 'covers' / f'{digest}.jpg'
            verified = cached.read_bytes()
            cached.write_bytes(b'broken')
            self.assertEqual(cli.main(args + apply), 1)
            self.assertEqual(f.read_bytes(), before)
            cached.write_bytes(verified)
            def interrupted(path):
                if path == root:
                    raise KeyboardInterrupt
                normal_sync(path)

            normal_sync = flac.sync_dir
            with patch('flac_artwork.sync_dir', side_effect=interrupted), self.assertRaises(SystemExit) as error:
                cli.main(args + apply)
            self.assertEqual(error.exception.code, 130)
            self.assertEqual(cli.report_data(report)['rows'][0]['write']['state'], 'prepared')
            self.assertEqual(flac.FLAC(f).pictures[0].data, verified)
            self.assertEqual(cli.main(args + apply), 0)
            self.assertEqual(cli.report_data(report)['rows'][0]['write']['state'], 'applied')
            with patch('flac_artwork.sync_dir', side_effect=interrupted), self.assertRaises(SystemExit) as error:
                cli.main(args + ['--rollback', '--confirm-write'])
            self.assertEqual(error.exception.code, 130)
            self.assertEqual(cli.report_data(report)['rows'][0]['write']['state'], 'restoring')
            self.assertEqual(cli.main(args + ['--rollback', '--confirm-write']), 0)
            self.assertEqual(f.read_bytes(), before)
            self.assertEqual(cli.report_data(report)['rows'][0]['write']['state'], 'rolled_back')

    def test_path_safety(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d) / 'music'
            root.mkdir()
            track = root / 'track.flac'
            track.write_bytes(b'fLaC')
            alias = root / 'alias.flac'
            alias.symlink_to(track)
            with self.assertRaises(ValueError):
                flac.safe_path(alias, root)
            folder = root / 'alias'
            folder.symlink_to(root)
            with self.assertRaises(ValueError):
                flac.safe_path(folder / track.name, root)
            os.link(track, root / 'hard.flac')
            with self.assertRaises(ValueError):
                flac.safe_path(track, root)
            with self.assertRaises(ValueError):
                flac.safe_path(root.parent / 'away.flac', root)

    def test_resume_only_retries_unfinished(self):
        with tempfile.TemporaryDirectory() as d:
            report = Path(d) / 'pilot.json'
            catalog = Mock()
            catalog.http.cache = Path(d)
            first, second = Path(d) / 'first.flac', Path(d) / 'second.flac'
            def row(path, status='matched'):
                return dict(path=str(path), status=status)
            with patch('fix_album_art.scan_one', side_effect=[row(first), KeyboardInterrupt]):
                with self.assertRaises(KeyboardInterrupt):
                    cli.scan([first, second], Path(d), report, catalog, False)
            self.assertEqual(len(json.loads(report.read_text())['rows']), 1)
            with patch('fix_album_art.scan_one', return_value=row(second)) as scan:
                cli.scan([first, second], Path(d), report, catalog, False)
                scan.assert_called_once()
                self.assertEqual(scan.call_args.args[0], second)
            self.assertEqual(len(json.loads(report.read_text())['rows']), 2)


if __name__ == '__main__':
    unittest.main()
