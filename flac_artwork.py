"""Inspect native FLACs and safely replace selected picture blocks."""
import hashlib
import io
import os
from pathlib import Path
import re
import shutil
import stat
import tempfile

from mutagen.flac import FLAC, Picture
from PIL import Image, UnidentifiedImageError

MAX_IMAGE = 12 * 1024 * 1024
MAX_PIXELS = 25_000_000
IDS = {
    'isrc': ('isrc',), 'upc': ('upc', 'barcode', 'ean'),
    'apple_track_id': ('apple_music_track_id', 'itunes_track_id', 'itunestrackid', 'itunescatalogid'),
    'apple_album_id': ('apple_music_album_id', 'itunes_album_id', 'itunesalbumid'),
    'deezer_track_id': ('deezer_track_id', 'deezertrackid'),
    'deezer_album_id': ('deezer_album_id', 'deezeralbumid', 'deezer_release_id'),
    'mb_release_id': ('musicbrainz_albumid', 'musicbrainz_releaseid'),
    'mb_recording_id': ('musicbrainz_trackid', 'musicbrainz_recordingid'),
    'mb_track_id': ('musicbrainz_releasetrackid',),
}


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def sync_dir(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def atomic_write(path, data):
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix='.artwork-', delete=False) as out:
        tmp = Path(out.name)
        try:
            out.write(data)
            out.flush()
            os.fsync(out.fileno())
            out.close()
            os.replace(tmp, path)
            sync_dir(path.parent)
        finally:
            tmp.unlink(missing_ok=True)


def safe_path(path, root):
    if not path.is_absolute() or not path.is_relative_to(root) or '..' in path.parts:
        raise ValueError('Path must be absolute and inside the music root')
    if path.suffix.lower() != '.flac':
        raise ValueError('Path must end in .flac')
    p = path
    while p != root:
        info = p.lstat()
        if stat.S_ISLNK(info.st_mode):
            raise ValueError('Symbolic link in music path')
        p = p.parent
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError('Expected a regular file with one hard link')
    return path


def identity(info):
    return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns,
            info.st_ctime_ns, info.st_mode, info.st_uid, info.st_gid, info.st_nlink]


def fingerprint(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as src:
        before = identity(os.fstat(src.fileno()))
        if not stat.S_ISREG(before[5]) or before[-1] != 1:
            raise ValueError('Cannot fingerprint a linked or nonregular file')
        content = hashlib.file_digest(src, 'sha256').hexdigest()
        if before != identity(path.lstat()):
            raise ValueError('File changed while reading')
    return {'stat': before, 'sha256': content}


def same_after_rename(current, expected):
    # A rename can change ctime without changing the file.
    return (current['sha256'] == expected['sha256']
            and current['stat'][:4] == expected['stat'][:4]
            and current['stat'][5:] == expected['stat'][5:])


def tags(m):
    all_tags = m.tags or {}

    def values(*keys):
        return list(dict.fromkeys(value for key in keys for value in all_tags.get(key, []) if value))

    def one(*keys):
        return next(iter(values(*keys)), '')

    def number(value):
        return int(value) if re.fullmatch(r'[0-9]{1,5}', value) else 0

    metadata = {name: one(*aliases) for name, aliases in IDS.items()}
    identifiers = {name: values(*aliases) for name, aliases in IDS.items() if values(*aliases)}
    metadata.update({name: one(name) for name in ('title', 'artist', 'album', 'albumartist', 'date')})
    metadata.update(
        artists=values('artist', 'artists'), albumartists=values('albumartist', 'albumartists'),
        performers=values('performer'), identifiers=identifiers, tag_names=sorted(all_tags.keys()),
        duration=m.info.length, sample_rate=m.info.sample_rate, channels=m.info.channels,
        bits_per_sample=m.info.bits_per_sample,
    )
    for key, total_aliases in (('track', ('tracktotal', 'totaltracks')),
                               ('disc', ('disctotal', 'totaldiscs'))):
        value, _, total = one(key + 'number').partition('/')
        metadata[key] = number(value)
        metadata[key + 's'] = number(one(*total_aliases) or total)
    return metadata


def prepare_image(data, minimum=300):
    if not data or len(data) > MAX_IMAGE:
        raise ValueError('Invalid image byte length')
    try:
        with Image.open(io.BytesIO(data), formats=('JPEG', 'PNG', 'WEBP')) as im:
            width, height = im.size
            if min(im.size) < minimum or width * height > MAX_PIXELS or getattr(im, 'n_frames', 1) != 1:
                raise ValueError('Image dimensions or frame count outside allowed range')
            im.load()
            if im.mode in ('RGBA', 'LA') or 'transparency' in im.info:
                rgba = im.convert('RGBA')
                rgb = Image.new('RGB', im.size, 'white')
                rgb.paste(rgba, mask=rgba.getchannel('A'))
            else:
                rgb = im.convert('RGB')
            rgb.thumbnail((1000, 1000), Image.Resampling.LANCZOS)
            if min(rgb.size) < minimum:
                raise ValueError('Preview would be too narrow after resizing')
            out = io.BytesIO()
            rgb.save(out, 'JPEG', quality=95)
            return out.getvalue(), *rgb.size
    except (OSError, UnidentifiedImageError, Image.DecompressionBombError) as e:
        raise ValueError('Invalid or undecodable cover image') from e


def make_picture(data, width, height):
    pic = Picture()
    pic.type = 3
    pic.mime = 'image/jpeg'
    pic.width, pic.height = width, height
    pic.depth = 24
    pic.data = data
    return pic


def native_content(path, removed_types):
    """Hash frames and all retained metadata payloads, including unknown block types."""
    with path.open('rb') as src:
        if src.read(4) != b'fLaC':
            raise ValueError('Expected a native FLAC stream')
        blocks = []
        while True:
            header = src.read(4)
            if len(header) != 4:
                raise ValueError('Truncated FLAC metadata header')
            kind = header[0] & 127
            size = int.from_bytes(header[1:], 'big')
            data = src.read(size)
            if len(data) != size or (not blocks and (kind != 0 or size != 34)):
                raise ValueError('Invalid FLAC metadata block')
            if kind != 1 and not (kind == 6 and len(data) >= 4
                                  and int.from_bytes(data[:4], 'big') in removed_types):
                blocks.append((kind, sha256(data)))
            if header[0] & 128:
                break
        if src.peek(2)[:2] not in (b'\xff\xf8', b'\xff\xf9'):
            raise ValueError('FLAC has no valid audio frame header')
        return blocks, hashlib.file_digest(src, 'sha256').hexdigest()


def outside(path, root):
    resolved = path.resolve()
    if path.is_symlink() or resolved.is_relative_to(root):
        raise ValueError('Reports, cache and backups must be outside the music root')
    return resolved


def permissions(path):
    info = path.stat()
    attrs = {k: sha256(os.getxattr(path, k)) for k in os.listxattr(path)}
    return [info.st_mode, info.st_uid, info.st_gid, attrs]


def copy_checked(src, dest):
    shutil.copy2(src, dest)
    a, b = src.stat(), dest.stat()
    if (a.st_uid, a.st_gid) != (b.st_uid, b.st_gid):
        os.chown(dest, a.st_uid, a.st_gid)
        shutil.copystat(src, dest)
    if permissions(src) != permissions(dest):
        raise ValueError('Could not preserve permissions or extended attributes')


def replace_cover(path, root, backups, expected, picture, legacy=False, ready=None):
    safe_path(path, root)
    if fingerprint(path) != expected:
        raise ValueError('FLAC changed since scan')
    backups = outside(backups, root)
    backups.mkdir(parents=True, exist_ok=True, mode=0o700)
    size = expected['stat'][2]
    if shutil.disk_usage(path.parent).free < size + len(picture.data) + 1024 * 1024:
        raise ValueError('Insufficient free space for a temporary FLAC')
    revision = sha256(repr(expected['stat']).encode())
    backup = backups / (sha256(os.fsencode(path)) + '-' + revision + '.flac')
    if not backup.exists():
        same_device = backups.stat().st_dev == path.parent.stat().st_dev
        if shutil.disk_usage(backups).free < size * (2 if same_device else 1) + len(picture.data) + 1024 * 1024:
            raise ValueError('Insufficient free space for the backup')
        with tempfile.NamedTemporaryFile(dir=backups, prefix='.backup-', delete=False) as tmp:
            temp_backup = Path(tmp.name)
            try:
                copy_checked(path, temp_backup)
                os.fsync(tmp.fileno())
                if fingerprint(temp_backup)['sha256'] != expected['sha256']:
                    raise ValueError('Backup verification failed')
                os.replace(temp_backup, backup)
            finally:
                temp_backup.unlink(missing_ok=True)
        sync_dir(backups)
    kept_permissions = permissions(path)
    if fingerprint(backup)['sha256'] != expected['sha256'] or permissions(backup) != kept_permissions:
        raise ValueError('Existing backup does not match original')

    with tempfile.NamedTemporaryFile(dir=path.parent, prefix='.artwork-', delete=False) as tmp:
        temp = Path(tmp.name)
        try:
            copy_checked(path, temp)
            m = FLAC(temp)
            other = [p for p in m.pictures if p.type == 0]
            front = [p for p in m.pictures if p.type == 3]
            if legacy and (front or len(other) != 1 or other[0].desc or other[0].mime == '-->'):
                raise ValueError('Legacy cover must be the sole undescribed Other picture, without a front cover')
            remove = {0, 3} if legacy else {3}
            kept = [p for p in m.pictures if p.type not in remove]
            before = native_content(temp, remove)
            m.clear_pictures()
            for p in [*kept, picture]:
                m.add_picture(p)
            m.save(temp)
            actual = [p.write() for p in FLAC(temp).pictures if p.type == 3]
            if actual != [picture.write()] or native_content(temp, {3}) != before:
                raise ValueError('Edited FLAC failed metadata, picture, or frame verification')
            shutil.copystat(path, temp)
            os.fsync(tmp.fileno())
            if permissions(temp) != kept_permissions:
                raise ValueError('Edited FLAC permissions changed')
            record = {'backup': str(backup), 'before': expected, 'after': fingerprint(temp),
                      'permissions': kept_permissions}
            if ready:
                ready(record)
            safe_path(path, root)
            if fingerprint(path) != expected:
                raise ValueError('FLAC changed before replacement')
            os.replace(temp, path)
            sync_dir(path.parent)
            return record
        finally:
            temp.unlink(missing_ok=True)


def restore(path, root, record, ready=None):
    safe_path(path, root)
    current = fingerprint(path)
    if not same_after_rename(current, record['after']) or permissions(path) != record['permissions']:
        raise ValueError('Current FLAC differs from the recorded applied version')
    backup = outside(Path(record['backup']), root)
    original = record['before']
    if fingerprint(backup)['sha256'] != original['sha256'] or permissions(backup) != record['permissions']:
        raise ValueError('Backup fingerprint mismatch')
    if shutil.disk_usage(path.parent).free < original['stat'][2] + 1024 * 1024:
        raise ValueError('Insufficient free space for rollback')
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix='.artwork-', delete=False) as tmp:
        temp = Path(tmp.name)
        try:
            copy_checked(backup, temp)
            os.fsync(tmp.fileno())
            restored = fingerprint(temp)
            if restored['sha256'] != original['sha256'] or restored['stat'][5:8] != original['stat'][5:8]:
                raise ValueError('Rollback copy failed verification')
            if ready:
                ready(restored)
            safe_path(path, root)
            if fingerprint(path) != current:
                raise ValueError('Current FLAC changed before rollback')
            os.replace(temp, path)
            sync_dir(path.parent)
        finally:
            temp.unlink(missing_ok=True)
