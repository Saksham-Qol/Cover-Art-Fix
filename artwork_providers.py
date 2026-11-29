"""Provider lookups, release validation and persistent artwork previews."""
from datetime import timezone
from email.utils import parsedate_to_datetime
import json
import re
import time
import unicodedata
from urllib.parse import urljoin, urlsplit

import requests

from flac_artwork import MAX_IMAGE, atomic_write, prepare_image, sha256

DEEZER = 'https://api.deezer.com'
APPLE = 'https://itunes.apple.com'
MB = 'https://musicbrainz.org/ws/2'
CAA = 'https://coverartarchive.org'
HOSTS = {'api.deezer.com', 'itunes.apple.com', 'musicbrainz.org'}
RATE = {'api.deezer.com': 1.0, 'itunes.apple.com': 3.2, 'musicbrainz.org': 1.1}
CACHE_TTL = 7 * 86400
MAX_JSON = 4 * 1024 * 1024
MBID = re.compile(r'[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}', re.I)


def norm(value):
    value = unicodedata.normalize('NFKC', value).casefold()
    value = re.sub(r"['’]", '', value).replace('&', ' and ')
    return ' '.join(re.findall(r'[^\W_]+', value))


def album_norm(value):
    return norm(re.sub(r'\s+[-–—]\s+single\s*$', '', value, flags=re.I))


def barcode(value):
    value = value.strip()
    return value.zfill(14) if re.fullmatch(r'[0-9]{8,14}', value) and value.strip('0') else ''


def isrc(value):
    value = value.upper().replace('-', '').strip()
    return value if re.fullmatch(r'[A-Z]{2}[A-Z0-9]{3}[0-9]{7}', value) else ''


def number(value):
    try:
        return int(value or 0)
    except (ValueError, TypeError):
        return 0


def same_id(local, remote, field):
    return bool(local.get(field) and str(local[field]).lower() == str(remote.get(field, '')).lower())


def artist_names(values):
    return {norm(name) for value in values for name in
            [value, *re.split(r'\s*(?:,| & | and | feat\.? | featuring )\s*', value, flags=re.I)]
            if name}


def track_search_reasons(local, remote):
    known = {k: v for k, v in local.items() if k not in ('albumartist', 'albumartists')}
    return reasons(known, remote)


def reasons(local, remote, *, exact=False):
    rejected = []
    if not remote.get('release_id'):
        rejected.append('Missing release ID')
    if not norm(local.get('title', '')) or norm(local['title']) != norm(remote.get('title', '')):
        rejected.append('Different track title or version')
    code, observed = isrc(local.get('isrc', '')), isrc(remote.get('isrc', ''))
    if code and observed and code != observed:
        rejected.append('Different ISRC')
    upc, remote_upc = barcode(local.get('upc', '')), barcode(remote.get('upc', ''))
    pinned = bool(upc and upc == remote_upc) or any(same_id(local, remote, key)
              for key in ('deezer_album_id', 'apple_album_id', 'mb_release_id'))
    local_album, remote_album = album_norm(local.get('album', '')), album_norm(remote.get('album', ''))
    if pinned:
        # The same barcode can spell a numbered "Step" subtitle in Roman numerals.
        local_album = re.sub(r'\bstep ii$', 'step 2', local_album)
        remote_album = re.sub(r'\bstep ii$', 'step 2', remote_album)
    if not local_album or local_album != remote_album:
        rejected.append('Different album title or edition')
    if upc and remote_upc and upc != remote_upc:
        rejected.append('Different release UPC')
    if exact and upc and not remote_upc and not pinned:
        rejected.append('Release UPC could not be verified')
    release_ids = ('deezer_album_id', 'apple_album_id', 'mb_release_id')
    recording_ids = ('deezer_track_id', 'apple_track_id', 'mb_recording_id', 'mb_track_id')
    for key in (*release_ids, *recording_ids):
        if local.get(key) and remote.get(key) and not same_id(local, remote, key):
            rejected.append(f'Different {key}')
        elif exact and local.get(key) and not remote.get(key) and not (
                (upc and upc == remote_upc)
                and (key in release_ids or (code and code == observed))):
            rejected.append(f'Tagged {key} could not be verified')
    for key, caption in [('artist', 'Track artist'), ('albumartist', 'Album artist')]:
        expected = [local.get(key, ''), *local.get(key + 's', [])]
        primary = norm(remote.get(key, ''))
        exact_credit = primary and primary in {norm(x) for x in expected}
        # The same barcode can be credited to one member of a collaboration in Deezer.
        corroborated = (pinned and primary and primary in artist_names(expected)
                        and (key == 'albumartist' or bool(code and code == observed)))
        if any(expected) and not (exact_credit or corroborated or (
                key == 'artist' and primary and primary in artist_names(expected)
                and bool(code and code == observed))):
            rejected.append(f'{caption} does not agree')
    if not remote.get('duration') or not local.get('duration') or abs(remote['duration'] - local['duration']) > 4:
        rejected.append('Duration differs by more than four seconds or is missing')
    for key in ('track', 'disc', 'tracks', 'discs'):
        if local.get(key) and remote.get(key) and local[key] != remote[key]:
            rejected.append(f'Different {key} number or total')
    if local.get('date', '')[:4].isdigit() and remote.get('date', '')[:4].isdigit():
        if local['date'][:4] != remote['date'][:4] or (
            not pinned and len(local['date']) == len(remote['date']) == 10
            and local['date'] != remote['date']
        ):
            rejected.append('Different release date')
    if not pinned and exact and not (remote.get('track') and remote.get('tracks') and remote.get('albumartist')):
        rejected.append('Track position, release track count or album artist is missing')
    return rejected


def check_url(url, *, image=False):
    p = urlsplit(url)
    host = p.hostname or ''
    valid_image_host = (host in {'cdn-images.dzcdn.net', 'coverartarchive.org', 'archive.org'}
                        or host.endswith('.archive.org'))
    if (p.scheme != 'https' or p.username is not None or p.password is not None
            or p.port not in (None, 443) or not (valid_image_host if image else host in HOSTS)):
        raise ValueError('URL must use HTTPS and an approved provider host')
    return host


class APIError(Exception):
    pass


class HTTP:
    def __init__(self, cache, delay=0):
        self.cache = cache
        self.delay = delay
        self.next = {}
        self.session = requests.Session()
        self.session.headers['User-Agent'] = 'PersonalFLACArtwork/2.0 (local music-library maintenance)'
        for folder in ('requests', 'covers'):
            (cache / folder).mkdir(parents=True, exist_ok=True, mode=0o700)

    def _cooldown(self, host):
        return self.cache / 'requests' / f'{host}.retry'

    def fetch(self, url, params=None, *, image=False, allow_missing=False):
        site = check_url(url, image=image)
        cooldown = self._cooldown(site)
        for attempt in range(3):
            if cooldown.exists() and float(cooldown.read_text()) > time.time():
                raise APIError(f'{site}: provider cooldown is active')
            pause = self.next.get(site, 0) - time.monotonic()
            if pause > 0:
                time.sleep(pause)
            self.next[site] = time.monotonic() + max(self.delay, RATE.get(site, 1.0))
            retry = None
            try:
                target = url
                for _ in range(5):
                    check_url(target, image=image)
                    with self.session.get(target, params=params if target == url else None,
                                          stream=True, allow_redirects=False, timeout=(6, 12)) as r:
                        if r.is_redirect:
                            if not image:
                                raise APIError(f'{site}: unexpected metadata redirect')
                            target = urljoin(target, r.headers['Location'])
                            # The Archive sometimes advertises an HTTP URL for the same HTTPS resource.
                            target = re.sub(r'^http://', 'https://', target)
                            continue
                        if r.status_code == 404 and allow_missing:
                            return None
                        if r.status_code == 429 or r.status_code in (408, 500, 502, 503, 504):
                            retry = r.headers.get('Retry-After')
                            error = f'HTTP {r.status_code}'
                            break
                        if r.status_code != 200:
                            error = f'HTTP {r.status_code}'
                            if r.status_code in (401, 403):
                                atomic_write(cooldown, str(time.time() + 120).encode())
                            raise APIError(f'{site}: {error}')
                        bound = MAX_IMAGE if image else MAX_JSON
                        body = bytearray()
                        deadline = time.monotonic() + 30
                        for data in r.iter_content(65536):
                            body.extend(data)
                            if len(body) > bound or time.monotonic() > deadline:
                                raise APIError(f'{site}: response exceeded size or time limit')
                        return bytes(body)
                else:
                    raise APIError(f'{site}: too many redirects')
            except requests.RequestException as e:
                error = type(e).__name__
            pause = 2 ** (attempt + 1)
            if retry:
                try:
                    pause = max(0, int(retry))
                except ValueError:
                    try:
                        stamp = parsedate_to_datetime(retry)
                        pause = max(0, stamp.replace(tzinfo=stamp.tzinfo or timezone.utc).timestamp() - time.time())
                    except (ValueError, OverflowError, AttributeError):
                        pass
            if attempt == 2 or pause > 12:
                atomic_write(cooldown, str(time.time() + max(pause, 60)).encode())
                raise APIError(f'{site}: {error}')
            time.sleep(pause)
        raise AssertionError('unreachable')

    def json(self, url, **params):
        host = check_url(url, image=url.startswith(CAA + '/'))
        path = urlsplit(url).path
        entity = re.fullmatch(r'/(?:album|track)/[^/]+', path) or re.fullmatch(
            r'/ws/2/(?:release|recording|isrc)/[^/]+', path)
        allow_missing = bool(entity or host == 'coverartarchive.org')
        expected = ('results' if host == 'itunes.apple.com' else
                    'images' if host == 'coverartarchive.org' else
                    'recordings' if path.startswith('/ws/2/isrc/') else
                    'releases' if path == '/ws/2/release' else
                    'data' if path.startswith('/search') or path.endswith('/tracks') else 'id')
        key = sha256(json.dumps([url, params], sort_keys=True).encode())
        entry = self.cache / 'requests' / f'{key}.json'
        if entry.exists() and time.time() - entry.stat().st_mtime < CACHE_TTL:
            try:
                cached = json.loads(entry.read_text())
            except (UnicodeError, ValueError):
                cached = None
            if isinstance(cached, dict) and (expected in cached or (cached == {} and allow_missing)):
                return cached
        raw = self.fetch(url, params, image=host == 'coverartarchive.org',
                         allow_missing=allow_missing)
        try:
            data = json.loads(raw) if raw is not None else {}
        except (UnicodeError, ValueError) as e:
            raise APIError(f'{host}: invalid JSON') from e
        if not isinstance(data, dict):
            raise APIError(f'{host}: unexpected response')
        if host == 'api.deezer.com' and data.get('error'):
            code = str(data['error'].get('code'))
            if code in ('4', '700'):
                atomic_write(self._cooldown(host), str(time.time() + 60).encode())
            if code != '800':
                raise APIError(f'Deezer API error {code}: {data["error"].get("message", "")}')
            data = {'data': []} if expected == 'data' else {}
        else:
            if raw is not None and (expected not in data or (
                    expected != 'id' and not isinstance(data[expected], list))):
                raise APIError(f'{host}: response missing {expected}')
        atomic_write(entry, json.dumps(data, ensure_ascii=False).encode())
        return data

    def store_cover(self, data, minimum=300):
        image, width, height = prepare_image(data, minimum=minimum)
        digest = sha256(image)
        path = self.cache / 'covers' / f'{digest}.jpg'
        if not path.exists() or sha256(path.read_bytes()) != digest:
            atomic_write(path, image)
        return {'sha256': digest, 'width': width, 'height': height, 'type': 'front'}

    def preview(self, remote):
        url = remote['url']
        if remote['provider'] == 'Deezer' and not re.match(
                r'^/images/cover/[0-9a-f]{32}/', urlsplit(url).path, re.I):
            raise ValueError('Deezer did not supply an album cover image ID')
        key = sha256(json.dumps([remote['provider'], remote['release_id'], url]).encode())
        entry = self.cache / 'requests' / f'{key}.cover.json'
        if entry.exists():
            cover = json.loads(entry.read_text())
            path = self.cache / 'covers' / (cover['sha256'] + '.jpg')
            if path.is_file() and sha256(path.read_bytes()) == cover['sha256']:
                return cover
        cover = self.store_cover(self.fetch(url, image=True))
        atomic_write(entry, json.dumps(cover).encode())
        return cover


def result(candidates, errors):
    assets = [c for c in candidates if c.get('cover')]
    if len({c['cover']['sha256'] for c in assets}) > 1:
        return 'ambiguous', None
    if errors:
        return 'api_error', None
    if assets:
        return 'matched', assets[0].get('id')
    return 'unresolved', None


def deezer_track(row, album=None):
    release = album or row.get('album', {})
    title = row.get('title', '')
    version = row.get('title_version', '')
    if norm(version) and not (' ' + norm(title)).endswith(' ' + norm(version)):
        title = f'{title} {version}'
    return dict(
        provider='Deezer', title=title, album=release.get('title', ''),
        artist=row.get('artist', {}).get('name', ''),
        albumartist=release.get('artist', {}).get('name', ''),
        contributors=[x.get('name', '') for x in row.get('contributors', [])],
        isrc=row.get('isrc', ''), duration=number(row.get('duration')),
        release_id=str(release.get('id') or ''), track_id=str(row.get('id') or ''),
        deezer_track_id=str(row.get('id') or ''), deezer_album_id=str(release.get('id') or ''),
        track=number(row.get('track_position')), disc=number(row.get('disk_number')),
        tracks=number(release.get('nb_tracks')),
        upc=str(release.get('upc') or ''), date=release.get('release_date', ''),
        url=release.get('cover_xl') or release.get('cover_big', ''),
    )


def credit(entry):
    return ''.join(c.get('name', '') + c.get('joinphrase', '') for c in entry.get('artist-credit', []))


class Catalog:
    def __init__(self, http):
        self.http = http

    def deezer_isrc(self, local):
        code = isrc(local.get('isrc', ''))
        row = self.http.json(f'{DEEZER}/track/isrc:{code}') if code else {}
        if not row:
            return None
        candidate = deezer_track(row)
        if isrc(candidate['isrc']) != code:
            candidate['warning'] = 'ISRC endpoint returned a different or missing ISRC'
        return candidate

    def deezer_release(self, local, release):
        listing = release.get('tracks', {})
        tracks = list(listing.get('data', []))
        total = number(release.get('nb_tracks'))
        for start in range(len(tracks), min(total, 300), 100):
            tracks.extend(self.http.json(f'{DEEZER}/album/{release["id"]}/tracks',
                                         index=start, limit=100).get('data', []))
        for row in tracks:
            if norm(row.get('title', '')) != norm(local['title']) and norm(row.get('title_short', '')) != norm(local['title']):
                continue
            tid = number(row.get('id'))
            if tid:
                detail = self.http.json(f'{DEEZER}/track/{tid}')
                if detail:
                    candidate = deezer_track(detail, release)
                    candidate['source'] = 'release track list'
                    if number(detail.get('album', {}).get('id')) != number(release.get('id')):
                        candidate['warning'] = 'Track detail points to a different release'
                    yield candidate

    def deezer_direct(self, local):
        aid = number(local.get('deezer_album_id'))
        tid = number(local.get('deezer_track_id'))
        release = self.http.json(f'{DEEZER}/album/{aid}') if aid else {}
        if not release and tid:
            detail = self.http.json(f'{DEEZER}/track/{tid}')
            if rid := number(detail.get('album', {}).get('id')):
                release = self.http.json(f'{DEEZER}/album/{rid}')
        if not release and (upc := barcode(local.get('upc', ''))):
            for value in dict.fromkeys([upc.lstrip('0'), local['upc'].strip()]):
                release = self.http.json(f'{DEEZER}/album/upc:{value}')
                if release:
                    break
        if release:
            yield from self.deezer_release(local, release)

    def deezer_from_isrc(self, local):
        match = self.deezer_isrc(local)
        if not match:
            return
        if match.get('warning') or track_search_reasons(local, match):
            yield dict(match, source='ISRC lookup', url='')
        elif rid := number(match['release_id']):
            release = self.http.json(f'{DEEZER}/album/{rid}')
            if release:
                yield from self.deezer_release(local, release)

    def deezer_search(self, local, endpoint):
        known = set()
        if endpoint == 'search':
            primary = re.split(r',| & | feat\.? ', local['artist'], maxsplit=1, flags=re.I)[0]
            query = f'track:"{local["title"]}" artist:"{primary}"'
        else:
            artist = (local.get('albumartist') or local['artist']).split(',')[0]
            query = f'album:"{local["album"]}" artist:"{artist}"'
        rows = self.http.json(f'{DEEZER}/{endpoint}', q=query.replace('\n', ' '), limit=25).get('data', [])
        for row in rows:
            if endpoint == 'search':
                candidate = deezer_track(row)
                if track_search_reasons(local, candidate):
                    yield dict(candidate, source='track search', url='')
                    continue
                album = row.get('album', {})
            else:
                album = row
                if album_norm(album.get('title', '')) != album_norm(local['album']):
                    continue
            rid = number(album.get('id'))
            if rid and rid not in known:
                known.add(rid)
                release = self.http.json(f'{DEEZER}/album/{rid}')
                if release:
                    yield from self.deezer_release(local, release)

    def musicbrainz(self, local):
        release_id = local.get('mb_release_id', '')
        targets = [release_id] if MBID.fullmatch(release_id) else []
        if not targets and (upc := barcode(local.get('upc', ''))):
            variants = dict.fromkeys([upc.lstrip('0'), upc, local['upc'].strip()])
            query = ' OR '.join(f'barcode:{code}' for code in variants)
            entries = self.http.json(f'{MB}/release', query=query, fmt='json', limit=25).get('releases', [])
            targets.extend(x['id'] for x in entries if MBID.fullmatch(x.get('id', '')))
        if not targets and not local.get('upc'):
            recording = local.get('mb_recording_id', '')
            params = {'inc': 'releases', 'fmt': 'json'}
            if MBID.fullmatch(recording):
                recordings = [self.http.json(f'{MB}/recording/{recording}', **params)]
            elif code := isrc(local.get('isrc', '')):
                recordings = self.http.json(f'{MB}/isrc/{code}', **params).get('recordings', [])
            else:
                recordings = []
            targets.extend(r['id'] for row in recordings for r in row.get('releases', [])
                           if album_norm(r.get('title', '')) == album_norm(local['album'])
                           and MBID.fullmatch(r.get('id', '')))
        for rid in list(dict.fromkeys(targets))[:25]:
            release = self.http.json(f'{MB}/release/{rid}', inc='recordings+artist-credits+isrcs', fmt='json')
            if not release:
                continue
            media = release.get('media', [])
            for medium in media:
                for track in medium.get('tracks', []):
                    rec = track.get('recording', {})
                    title = track.get('title') or rec.get('title', '')
                    if norm(title) != norm(local['title']):
                        continue
                    codes = rec.get('isrcs', [])
                    code = isrc(local.get('isrc', ''))
                    candidate = dict(provider='MusicBrainz / Cover Art Archive', source='release track list',
                        release_id=rid, track_id=track.get('id', ''), mb_release_id=rid,
                        mb_recording_id=rec.get('id', ''), mb_track_id=track.get('id', ''),
                        title=title, artist=credit(track) or credit(rec), album=release.get('title', ''),
                        albumartist=credit(release), duration=number(track.get('length') or rec.get('length')) / 1000,
                        track=number(track.get('position')), tracks=sum(number(m.get('track-count')) for m in media),
                        disc=number(medium.get('position')), discs=len(media), upc=release.get('barcode') or '',
                        date=release.get('date') or '', isrc=code if code in codes else next(iter(codes), ''),
                        url='')
                    if release.get('status') != 'Official':
                        candidate['warning'] = 'MusicBrainz release is not marked official'
                    if not reasons(local, candidate, exact=True) and not candidate.get('warning'):
                        listing = self.http.json(f'{CAA}/release/{rid}')
                        fronts = [x for x in listing.get('images', []) if x.get('front') and x.get('approved')]
                        for front in fronts:
                            url = front.get('thumbnails', {}).get('1200') or front.get('image', '')
                            if url:
                                yield dict(candidate, url=re.sub(r'^http://', 'https://', url))
                        if fronts and any(x.get('image') or x.get('thumbnails', {}).get('1200') for x in fronts):
                            continue
                    yield candidate

    def itunes(self, local, country):
        aid = number(local.get('apple_album_id'))
        tid = number(local.get('apple_track_id'))
        upc = barcode(local.get('upc', ''))
        if tid and not aid:
            tracks = self.http.json(f'{APPLE}/lookup', country=country, id=tid).get('results', [])
            aid = number(next((x.get('collectionId') for x in tracks if x.get('trackId') == tid), 0))
        params = {'id': aid} if aid else {'upc': upc.lstrip('0')} if upc else {}
        rows = (self.http.json(f'{APPLE}/lookup', country=country, entity='song', **params)
                .get('results', []) if params else [])
        collections = {x.get('collectionId'): x for x in rows if x.get('wrapperType') == 'collection'}
        via_upc = bool(params.get('upc') and collections)
        if not rows:
            primary = re.split(r',| & | feat\.? ', local['artist'], maxsplit=1, flags=re.I)[0]
            rows = self.http.json(f'{APPLE}/search', country=country, media='music', entity='song',
                                  term=f'{local["title"]} {primary}', limit=25).get('results', [])
            ids = {number(row.get('collectionId')) for row in rows
                   if album_norm(row.get('collectionName', '')) == album_norm(local['album'])
                   and norm(row.get('trackName', '')) == norm(local['title'])}
            for found in sorted(ids - {0}):
                release = self.http.json(f'{APPLE}/lookup', country=country, entity='song', id=found)
                collections.update({x.get('collectionId'): x for x in release.get('results', [])
                                    if x.get('wrapperType') == 'collection'})
        for row in rows:
            if row.get('kind') != 'song':
                continue
            coll = collections.get(row.get('collectionId'), {})
            aid = str(row.get('collectionId') or '')
            tid = str(row.get('trackId') or '')
            yield dict(provider='iTunes', source='storefront ' + country, title=row.get('trackName', ''),
                       artist=row.get('artistName', ''), album=row.get('collectionName', ''),
                       albumartist=coll.get('artistName', ''), date=coll.get('releaseDate', '')[:10],
                       track=number(row.get('trackNumber')), tracks=number(row.get('trackCount')),
                       disc=number(row.get('discNumber')), discs=number(row.get('discCount')),
                       upc=upc if via_upc and coll else '', duration=number(row.get('trackTimeMillis')) / 1000,
                       release_id=aid, track_id=tid, apple_album_id=aid, apple_track_id=tid,
                       page=row.get('collectionViewUrl', ''), url='')

    def lookup(self, local):
        candidates, errors = [], []
        lookups = [('deezer_direct', self.deezer_direct, ()), ('deezer_isrc', self.deezer_from_isrc, ()),
                   ('deezer_track_search', self.deezer_search, ('search',)),
                   ('deezer_album_search', self.deezer_search, ('search/album',)),
                   ('musicbrainz', self.musicbrainz, ()),
                   ('itunes_IN', self.itunes, ('IN',)), ('itunes_US', self.itunes, ('US',))]
        for stage, search, params in lookups:
            try:
                for remote in search(local, *params):
                    remote['reasons'] = reasons(local, remote, exact=True)
                    if remote.get('warning'):
                        remote['reasons'].append(remote['warning'])
                    if not remote['reasons'] and remote.get('url'):
                        try:
                            remote['cover'] = self.http.preview(remote)
                        except ValueError as e:
                            remote['reasons'].append(str(e))
                        except APIError as e:
                            errors.append({'stage': 'preview', 'error': str(e)})
                            remote['reasons'].append(str(e))
                    elif not remote['reasons']:
                        remote['reasons'].append('Release metadata only; front cover unavailable')
                    remote['id'] = sha256(json.dumps(remote, sort_keys=True).encode())[:16]
                    if not any(x['id'] == remote['id'] for x in candidates):
                        candidates.append(remote)
            except (APIError, ValueError, KeyError, TypeError, AttributeError) as e:
                errors.append({'stage': stage, 'error': str(e)})
            # A direct, verified release is sufficient when every inspected cover agrees.
            if search == self.deezer_direct and not errors and any(x.get('cover') for x in candidates):
                break
        return candidates, errors
