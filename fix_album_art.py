#!/usr/bin/env python3
"""Review and repair embedded FLAC front covers for an explicit target list."""
import argparse
from collections import Counter
from contextlib import contextmanager
import csv
import fcntl
from html import escape
import io
import json
import os
from pathlib import Path
import re
from urllib.parse import quote

from mutagen import MutagenError
from PIL import Image

from artwork_providers import Catalog, HTTP, result
from flac_artwork import (FLAC, MAX_IMAGE, atomic_write, fingerprint, make_picture, outside,
                          replace_cover, restore, safe_path, same_after_rename, sha256, tags)

SCHEMA = 2
DEFAULT_ROOT = Path.home() / 'Music' / 'Alacarte'
DEFAULT_CACHE = Path(__file__).resolve().parent / '.artwork-cache'


def json_write(path, data):
    atomic_write(path, (json.dumps(data, ensure_ascii=False, indent=2) + '\n').encode())


def report_data(report):
    data = json.loads(report.read_text())
    if not isinstance(data, dict) or data.get('schema') != SCHEMA:
        raise ValueError('This report predates explicit approvals. Use a new report filename for the scan')
    return data


def scan_one(path, root, catalog):
    row = {'path': str(path), 'status': 'unresolved', 'candidates': [], 'errors': []}
    try:
        safe_path(path, root)
        initial = fingerprint(path)
        with path.open('rb') as stream:
            if stream.read(4) != b'fLaC':
                raise ValueError('Invalid native FLAC signature')
        audio = FLAC(path)
        row['metadata'] = local = tags(audio)
        row['pictures'] = []
        for pic in audio.pictures:
            details = {'type': pic.type, 'mime': pic.mime, 'description': pic.desc,
                       'width': pic.width, 'height': pic.height, 'bytes': len(pic.data),
                       'sha256': sha256(pic.data)}
            if pic.type in (0, 3) and pic.mime != '-->':
                try:
                    details['preview'] = catalog.http.store_cover(pic.data, minimum=1)
                except ValueError as e:
                    details['preview_error'] = str(e)
            row['pictures'].append(details)
        if fingerprint(path) != initial:
            raise ValueError('FLAC changed during tag inspection')
        row['fingerprint'] = initial
        if not all(local[key] for key in ('title', 'artist', 'album', 'duration')):
            row['reason'] = 'Missing title, artist, album or duration'
        elif any(len(set(values)) > 1 for values in local['identifiers'].values()):
            row['reason'] = 'Conflicting values for the same identifier'
        else:
            row['candidates'], row['errors'] = catalog.lookup(local)
            row['status'], row['recommendation'] = result(row['candidates'], row['errors'])
            if row['status'] == 'unresolved':
                row['reason'] = 'No validated front cover for the tagged release'
    except FileNotFoundError as e:
        row.update(status='missing', reason=str(e))
    except (OSError, ValueError, MutagenError) as e:
        row.update(status='invalid', reason=str(e))
    return row


def export(report, data):
    json_write(report, data)
    out = io.StringIO(newline='')
    writer = csv.writer(out)
    writer.writerow(['row', 'path', 'status', 'title', 'track artist', 'album', 'album artist',
                     'ISRC', 'UPC', 'provider', 'release ID', 'track ID', 'duration difference',
                     'cover SHA-256', 'URL', 'reasons', 'approved candidate', 'write state', 'write error'])
    for index, row in enumerate(data['rows'], 1):
        local = row.get('metadata', {})
        for c in row.get('candidates') or [{}]:
            reason = [*c.get('reasons', []), *(e['error'] for e in row.get('errors', []))]
            if row.get('reason'):
                reason.append(row['reason'])
            delta = round(c['duration'] - local['duration'], 3) if c.get('duration') and local else ''
            writer.writerow([index, row['path'], row['status'], local.get('title', ''), local.get('artist', ''),
                             local.get('album', ''), local.get('albumartist', ''), local.get('isrc', ''),
                             local.get('upc', ''), c.get('provider', ''), c.get('release_id', ''),
                             c.get('track_id', ''), delta, c.get('cover', {}).get('sha256', ''),
                             c.get('url', ''), ' | '.join(reason), row.get('approval', {}).get('candidate', ''),
                             row.get('write', {}).get('state', ''), row.get('write_error', '')])
    atomic_write(report.with_suffix('.csv'), out.getvalue().encode())
    remaining = [r['path'] for r in data['rows'] if r['status'] != 'matched' and not r.get('approval')]
    remaining.extend(data['paths'][len(data['rows']):])
    atomic_write(report.with_suffix('.remaining.txt'), ''.join(f'{p}\n' for p in remaining).encode())


def preview(report, data):
    title = 'FLAC artwork review'
    html = [
        '<!doctype html><html lang="en"><meta charset="utf-8">',
        f'<title>{title}</title>',
        '<style>body{font:16px system-ui;max-width:72em;margin:2em auto;padding:0 1em}'
        'section{border-top:1px solid #aaa;margin:1em 0;padding:0 0 1em}'
        'figure{display:inline-block;vertical-align:top;margin:.5em 1em .5em 0;max-width:18em}'
        'img{width:160px;height:160px;object-fit:contain}small,code{overflow-wrap:anywhere}</style>',
        f'<h1>{title}</h1><p>{escape(str(dict(Counter(r["status"] for r in data["rows"]))))}</p>',
    ]

    def image_link(cover, label):
        digest = cover['sha256']
        image = Path(data['cache']) / 'covers' / f'{digest}.jpg'
        relative = quote(os.path.relpath(image, report.parent))
        return f'<a href="{relative}"><img loading="lazy" src="{relative}" alt="{escape(label)}"></a>'

    for index, row in enumerate(data['rows'], 1):
        local = row.get('metadata', {})
        label = escape(local.get('title') or Path(row['path']).name)
        html.extend([f'<section id="track-{index}"><h2>{index}. {label}</h2>',
                     f'<p>{escape(local.get("artist", ""))} · {escape(local.get("album", ""))}</p>',
                     f'<p>{escape(row["status"])} · <small>{escape(row["path"])}</small></p>'])
        for picture in row.get('pictures', []):
            if cover := picture.get('preview'):
                caption = f'Current picture · FLAC type {picture["type"]}'
                html.append(f'<figure>{image_link(cover, caption)}<figcaption>{caption}</figcaption></figure>')
        for c in row.get('candidates', []):
            if cover := c.get('cover'):
                approved = ' · Approved' if row.get('approval', {}).get('candidate') == c['id'] else ''
                recommended = ' · Suggested' if row.get('recommendation') == c['id'] else ''
                caption = escape(c['provider'] + ' · ' + c['album'] + approved + recommended)
                html.append(f'<figure>{image_link(cover, caption)}<figcaption>{caption}<br>'
                            f'{cover["width"]} × {cover["height"]}<br>Candidate <code>{c["id"]}</code><br>'
                            f'SHA-256 <code>{cover["sha256"]}</code></figcaption></figure>')
        details = [e['error'] for e in row.get('errors', [])]
        if row.get('reason'):
            details.append(row['reason'])
        for candidate in row.get('candidates', []):
            fields = [candidate.get(k, '') for k in ('provider', 'title', 'artist', 'album', 'release_id')]
            details.append(' · '.join(str(x) for x in fields if x) + ' — '
                           + (', '.join(candidate.get('reasons', [])) or 'Validated release cover'))
        if details:
            html.append(f'<details><summary>Matching evidence and rejected candidates ({len(details)})</summary><ul>')
            html.extend(f'<li>{escape(item)}</li>' for item in details)
            html.append('</ul></details>')
        html.append('</section>')
    atomic_write(report.with_suffix('.html'), '\n'.join(html).encode())


def scan(paths, root, report, catalog, retry):
    wanted = [str(p) for p in paths]
    cache = str(catalog.http.cache)
    data = {'schema': SCHEMA, 'root': str(root), 'cache': cache, 'paths': wanted, 'rows': []}
    if report.exists():
        data = report_data(report)
        if (data['root'], data['cache'], data['paths']) != (str(root), cache, wanted):
            raise ValueError('Resume requires the same root, cache and ordered targets. Use a new report')
    else:
        export(report, data)
    try:
        for i, path in enumerate(paths):
            if i < len(data['rows']):
                previous = data['rows'][i]
                if previous.get('approval') or previous.get('write'):
                    continue
                if previous['status'] not in ('api_error', 'missing', 'invalid') and not (
                    retry and previous['status'] in ('unresolved', 'ambiguous')
                ):
                    continue
                data['rows'][i] = scan_one(path, root, catalog)
            else:
                data['rows'].append(scan_one(path, root, catalog))
            row = data['rows'][i]
            export(report, data)
            print(f'[{i + 1}/{len(paths)}] {row["status"]} {path.name}', flush=True)
    finally:
        export(report, data)
        preview(report, data)
    counts = Counter(r['status'] for r in data['rows'])
    print(', '.join(f'{k}={counts[k]}' for k in ('matched', 'ambiguous', 'unresolved', 'api_error', 'missing', 'invalid')))
    print(report.with_suffix('.html'))
    return data


def select_row(data, index, paths):
    if not 1 <= index <= len(data['rows']):
        raise ValueError('Row number is outside the existing report')
    row = data['rows'][index - 1]
    if Path(row['path']) not in paths:
        raise ValueError('Report row is outside the selected targets')
    return row


def cached_picture(cache, c):
    info = c['cover']
    digest = info['sha256']
    if info['type'] != 'front' or not re.fullmatch(r'[0-9a-f]{64}', digest):
        raise ValueError('Invalid cover reference')
    path = cache / 'covers' / f'{digest}.jpg'
    with path.open('rb') as src:
        data = src.read(MAX_IMAGE + 1)
    if len(data) > MAX_IMAGE or sha256(data) != digest:
        raise ValueError('Cached preview hash does not match the approved image')
    with Image.open(io.BytesIO(data), formats=('JPEG',)) as image:
        if (image.size != (info['width'], info['height']) or max(image.size) > 1000
                or min(image.size) < 300):
            raise ValueError('Cached preview dimensions do not match')
        image.load()
    return make_picture(data, info['width'], info['height'])


def approve(row, root, cache, candidate_id, digest, legacy):
    path = safe_path(Path(row['path']), root)
    if row.get('write') or fingerprint(path) != row.get('fingerprint'):
        raise ValueError('Scan the current FLAC into a new report before approving')
    candidate = next((c for c in row['candidates'] if c['id'] == candidate_id and c.get('cover')
                      and not c.get('reasons')), None)
    if not candidate or candidate['cover']['sha256'] != digest:
        raise ValueError('Candidate and image hash must match a validated preview')
    cached_picture(cache, candidate)
    if legacy:
        pictures = row.get('pictures', [])
        others = [p for p in pictures if p['type'] == 0]
        if (len(others) != 1 or any(p['type'] == 3 for p in pictures)
                or others[0]['description'] or others[0]['mime'] == '-->'):
            raise ValueError('This file has no single undescribed Other picture eligible for replacement')
    row['approval'] = {'candidate': candidate_id, 'image_sha256': digest, 'legacy_other': legacy,
                       'fingerprint': row['fingerprint']}


def manual(row, root, http, image, evidence):
    if row.get('write') or fingerprint(safe_path(Path(row['path']), root)) != row.get('fingerprint'):
        raise ValueError('Scan the current FLAC into a new report before adding manual artwork')
    if not evidence or not evidence.strip():
        raise ValueError('Supply evidence identifying this exact release and its front cover')
    with image.open('rb') as src:
        cover = http.store_cover(src.read(MAX_IMAGE + 1))
    candidate = dict(provider='Manual', album=row['metadata']['album'], evidence=evidence,
                     cover=cover, reasons=[])
    candidate['id'] = sha256(json.dumps(candidate, sort_keys=True).encode())[:16]
    if not any(c['id'] == candidate['id'] for c in row['candidates']):
        row['candidates'].append(candidate)
    print(f'Candidate {candidate["id"]} SHA-256 {cover["sha256"]}')


@contextmanager
def lock_target(path, root):
    safe_path(path, root)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        safe_path(path, root)
        locked, current = os.fstat(fd), path.lstat()
        if (locked.st_dev, locked.st_ino) != (current.st_dev, current.st_ino):
            raise ValueError('The file was replaced before the write lock was acquired')
        yield
    finally:
        os.close(fd)


def writes(args, data, root, paths, cache, report):
    changed, errors = 0, 0
    for row in data['rows']:
        path = Path(row['path'])
        approval = row.get('approval')
        record = row.get('write', {})
        if path not in paths or not approval:
            continue
        try:
            with lock_target(path, root):
                current = fingerprint(path)
                if record.get('state') == 'prepared':
                    if same_after_rename(current, record['after']):
                        record['state'] = 'applied'
                        row.pop('write_error', None)
                        export(report, data)
                    elif current != record['before']:
                        raise ValueError('Interrupted apply found an unexpected file')
                if record.get('state') == 'restoring':
                    if same_after_rename(current, record['restored']):
                        record['state'] = 'rolled_back'
                        row.pop('write_error', None)
                        export(report, data)
                    elif not same_after_rename(current, record['after']):
                        raise ValueError('Interrupted rollback found an unexpected file')
                if args.rollback:
                    if record.get('state') not in ('applied', 'restoring'):
                        continue

                    def restoring(restored):
                        record.update(state='restoring', restored=restored)
                        export(report, data)

                    restore(path, root, record, restoring)
                    record['state'] = 'rolled_back'
                else:
                    if record.get('state') in ('applied', 'restoring', 'rolled_back'):
                        continue
                    if current != approval['fingerprint'] or current != row['fingerprint']:
                        raise ValueError('FLAC changed after approval')
                    candidate = next((c for c in row['candidates'] if c['id'] == approval['candidate']
                                      and not c.get('reasons') and c.get('cover', {}).get('sha256')
                                      == approval['image_sha256']), None)
                    if not candidate:
                        raise ValueError('Approved candidate is missing or changed')
                    picture = cached_picture(cache, candidate)

                    def prepared(record):
                        row['write'] = dict(record, state='prepared')
                        row.pop('write_error', None)
                        export(report, data)

                    replace_cover(path, root, args.backups, current, picture, approval['legacy_other'], prepared)
                    row['write']['state'] = 'applied'
                changed += 1
                row.pop('write_error', None)
                export(report, data)
                print(f'{row["write"]["state"]} {path}', flush=True)
        except (OSError, ValueError, KeyError, MutagenError) as e:
            errors += 1
            row['write_error'] = str(e)
            export(report, data)
            print(f'ERROR {path}: {e}', flush=True)
    print(f'Changed {changed}; errors {errors}')
    return 1 if errors else 0


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--root', type=Path, default=DEFAULT_ROOT)
    p.add_argument('--list', type=Path, default=Path(__file__).with_name('failed_flacs.txt'))
    p.add_argument('--report', type=Path, default=Path('artwork_matches.json'))
    p.add_argument('--cache', type=Path, default=DEFAULT_CACHE)
    p.add_argument('--limit', type=int)
    p.add_argument('--delay', type=float, default=0, help='Raise the minimum interval between requests, in seconds')
    p.add_argument('--retry', action='store_true', help='Retry unresolved and ambiguous rows')
    action = p.add_mutually_exclusive_group()
    action.add_argument('--approve', type=int, metavar='ROW')
    action.add_argument('--manual', type=int, metavar='ROW')
    action.add_argument('--apply', action='store_true')
    action.add_argument('--rollback', action='store_true')
    p.add_argument('--candidate')
    p.add_argument('--image-sha')
    p.add_argument('--replace-legacy-other', action='store_true')
    p.add_argument('--image', type=Path)
    p.add_argument('--evidence')
    p.add_argument('--confirm-write', action='store_true')
    p.add_argument('--backups', type=Path)
    args = p.parse_args(argv)
    if args.report.suffix != '.json' or (args.limit is not None and args.limit < 1):
        p.error('Use a .json report and a positive limit')
    if not 0 <= args.delay <= 60:
        p.error('--delay must be between 0 and 60')
    if (args.apply or args.rollback) and not args.confirm_write:
        p.error('Music writes require --confirm-write after explicit authorization')
    if args.apply and not args.backups:
        p.error('Apply requires an explicit --backups directory outside the music root')
    if args.approve is not None and not (args.candidate and args.image_sha):
        p.error('Approval requires both --candidate and --image-sha from the preview')
    if args.manual is not None and not (args.image and args.evidence):
        p.error('Manual selection requires --image and --evidence')

    try:
        root = args.root.resolve(strict=True)
        if not root.is_dir():
            raise ValueError('Music root must be a directory')
        report, cache = outside(args.report, root), outside(args.cache, root)
        report.parent.mkdir(parents=True, exist_ok=True)
        cache.mkdir(parents=True, exist_ok=True, mode=0o700)
        for folder in ('requests', 'covers'):
            outside(cache / folder, root)
        if args.backups:
            args.backups = outside(args.backups, root)
        paths = list(dict.fromkeys(Path(x) for x in args.list.read_text(encoding='utf-8-sig').splitlines() if x.strip()))
        if args.limit is not None:
            paths = paths[:args.limit]
        if not paths:
            raise ValueError('No target paths')
        with outside(report.parent / (report.name + '.lock'), root).open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with outside(cache / '.lock', root).open('a') as cache_lock:
                fcntl.flock(cache_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                http = HTTP(cache, args.delay)
                if not (args.apply or args.rollback or args.approve is not None or args.manual is not None):
                    scan(paths, root, report, Catalog(http), args.retry)
                    return 0
                data = report_data(report)
                if (data['root'], data['cache'], data['paths']) != (str(root), str(cache), list(map(str, paths))):
                    raise ValueError('Use the same root, cache and target list used for the report')
                if args.apply or args.rollback:
                    return writes(args, data, root, set(paths), cache, report)
                if args.approve is not None:
                    row = select_row(data, args.approve, paths)
                    approve(row, root, cache, args.candidate, args.image_sha, args.replace_legacy_other)
                else:
                    manual(select_row(data, args.manual, paths), root, http, args.image, args.evidence)
                export(report, data)
                preview(report, data)
    except (OSError, ValueError, KeyError, MutagenError) as e:
        p.exit(1, f'{e}\n')
    except KeyboardInterrupt:
        p.exit(130, 'Interrupted. Resume with the same command.\n')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
