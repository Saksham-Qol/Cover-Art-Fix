# FLAC artwork repair

The tool scans an explicit list of FLAC files and creates an HTML review of their current artwork, proposed front covers, and reasons candidates were rejected. Scanning and reviewing leave the music files untouched. Each cover must be approved before it can be applied.

See [RUN.md](RUN.md) for setup, a first scan, and the approval, apply, and rollback commands.

## Matching and review

The scan uses local release IDs and UPCs first. A verified Deezer release supplies its album metadata and track details. The fallback checks Deezer ISRC and structured track and album searches, MusicBrainz release or recording lookups and exact-release Cover Art Archive fronts, and public iTunes metadata in the India and US storefronts. iTunes metadata helps identify the edition. Apple limits the use of its promotional artwork to promoting the associated content, so Apple images are excluded from embedding. [Apple Search API terms](https://developer.apple.com/library/archive/documentation/AudioVideo/Conceptual/iTuneSearchAPI/)

Candidate validation checks title and version, recording artist, album title and album artist, duration within four seconds, and release and recording identifiers where available. It also checks comparable track/disc positions, counts and dates. A conflicting UPC or ISRC disqualifies a candidate. A search result is treated as evidence about the recording or the release it names. The exact-release track list is needed before using its artwork. Cover Art Archive results come from approved images explicitly marked as the front of that release.

The tool reports competing candidates when validated cover hashes differ. Re-encodes of the same artwork can produce different hashes and require visual review. A direct, verified Deezer release ends the search after its track and image validate. Requests have provider-specific rate limits, bounded retries and persistent cooldowns, and the report keeps provider errors distinct from no match. The HTTP cache lasts seven days. The validated preview cache is keyed by release and image URL and stores the exact bytes by SHA-256. Covers are resized down to a maximum of 1000 pixels per edge, with a minimum of 300 pixels after resizing and no upscaling.

A match is a proposal. Approval binds a chosen candidate and exact preview hash to the scanned file fingerprint. A user-supplied front can be added after documenting evidence for its release. After approval and authorization for live writes, apply makes a full backup outside the library, verifies an edited temporary copy, then atomically replaces the source. The check compares the FLAC frame payload and all retained non-padding metadata blocks by SHA-256, including stream info, tags, lyrics and unrelated pictures. It verifies the embedded front and preserves file permissions. The report records pending and completed writes for recovery and rollback.

## Limits

Coverage depends on release and storefront availability. A valid recording on another release remains ineligible. A cover can still be visually wrong in the provider's catalog, so review it before approving. Some matching editions are available only through Apple, where this tool records metadata for manual follow-up. Deezer track/disc position and date differences and MusicBrainz release-title variants can require manual review. The tool does not query Apple Music's developer API or require a token.

## License

The software is available under the [MIT License](LICENSE).
