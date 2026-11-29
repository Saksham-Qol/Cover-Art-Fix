# Running the FLAC artwork tool

Run these commands from the repository root in a POSIX shell such as Bash. You need `uv` for setup and Python 3.11 or newer on a Unix-like system. The tests also require the `flac` command on your PATH.

```sh
uv venv
uv pip install -r requirements.txt
.venv/bin/python -m unittest -v
```

## Read-only scans

Set `library_dir` to the absolute path of your music library. The scan list takes one FLAC path per line. To focus on one album, point `find` at its directory while keeping `--root` set to the library root.

```sh
library_dir="/path/to/music"
mkdir -p artwork-reports
find "$library_dir" -type f -iname '*.flac' | sort > artwork-reports/flacs.txt

.venv/bin/python fix_album_art.py --root "$library_dir" --list artwork-reports/flacs.txt --limit 5 --report artwork-reports/pilot_matches.json
.venv/bin/python fix_album_art.py --root "$library_dir" --list artwork-reports/flacs.txt --report artwork-reports/artwork_matches.json
```

Use the same report, ordered list, root, cache and limit to resume. A repeated scan retries API errors, missing or invalid files and unfinished work. Add `--retry` to revisit previous unresolved and ambiguous rows. Create a new report after changing a target's tags or when reviewing it from scratch.

Open the report's `.html` file in a browser after the scan. The `.json` report holds the full evidence and write history. The `.csv` has one row per candidate or failed track. The `.remaining.txt` file tracks unresolved, ambiguous, errored and unprocessed paths. It excludes proposed matches, which still need approval. Keep the report with its cache so that preview links and approved hashes remain available. By default the persistent cache is `.artwork-cache` in this folder. `--cache` selects an alternate directory outside the library.

## Select and approve one candidate

Use the row number, candidate ID and image SHA-256 from the HTML review. A pilot report requires the same `--limit 5` on every command that uses it.

```sh
row_number=1
candidate_id=copy_candidate_id_from_preview
image_sha=copy_image_sha_from_preview
.venv/bin/python fix_album_art.py --root "$library_dir" --list artwork-reports/flacs.txt --report artwork-reports/artwork_matches.json \
    --approve "$row_number" --candidate "$candidate_id" --image-sha "$image_sha"
```

When review confirms that the sole undescribed type 0 picture is the incorrect current cover, add `--replace-legacy-other` to that approval command. The default replaces front-cover blocks and keeps every picture of another type. The legacy option replaces that one explicitly identified type 0 image and preserves other picture types.

For a track you resolve manually, verify the exact release, recording and front cover from your source. Use an image you can use locally and record the evidence. Then open the preview and use the same approval command with the manual candidate and its SHA-256.

```sh
.venv/bin/python fix_album_art.py --root "$library_dir" --list artwork-reports/flacs.txt --report artwork-reports/artwork_matches.json \
    --manual "$row_number" --image ./verified-front.png \
    --evidence 'Source and release UPC, plus the checked recording title, artist and duration'
```

## Apply and rollback after live authorization

Both commands require explicit authorization for live music writes. Keep the JSON report and backup directory together with the reviewed cache. The report includes the original fingerprint, backup path and expected applied fingerprint for each write.

```sh
.venv/bin/python fix_album_art.py --root "$library_dir" --list artwork-reports/flacs.txt --report artwork-reports/artwork_matches.json \
    --apply --confirm-write --backups "$HOME/flac-artwork-backups"

.venv/bin/python fix_album_art.py --root "$library_dir" --list artwork-reports/flacs.txt --report artwork-reports/artwork_matches.json \
    --rollback --confirm-write
```

Rollback handles the applied entries from this report and verifies their current fingerprints before restoration. Resuming an interrupted apply or rollback uses the identical command. The tool records error reasons when it finds a file it cannot safely verify or restore. Keep the original backups if another application edits the FLAC after apply.
