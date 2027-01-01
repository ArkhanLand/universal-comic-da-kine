# Universal Comic Da Kine

Universal Comic Da Kine (UCD) is for technically inclined collectors who care
about what their electronic books and comics contain, where they came from,
and what changed along the way.

The goal is careful local data storage: immutable originals, useful metadata
with source attribution, reproducible transformations, and translation between
formats without forgetting provenance. UCD complements library organizers such
as Calibre by focusing on normalization, preservation, and conversion. It does
not aim to replace your collection catalog or reading application.

**Pre-1.0, early development.** Marvel Unlimited, fixed-layout Libby OverDrive
Read, and local CBZ inputs export to CBZ with ComicInfo XML and ComicBookInfo
ZIP-comment metadata. Original image bytes and per-fetch records are cached;
CBZ input retains source archives and image bytes by hash. The general
historical repository, transformation framework, and additional input/output
adapters described below are planned, not available features.

## What counts as a publication?

A UCD-native publication is an ordered sequence of static visual reading
units/pages. Read one at a time, in small groups/spreads, or by scrolling a
static work: the reader controls duration and progression. There is no
intrinsic playback clock. A work requiring time to be modeled is outside the
native model.

Comic image archives, discrete static PDF pages, fixed-layout EPUB, and static
webcomics fit in principle. Reflowable EPUB is not inherently native; neither
are animation, video, audio, or timed/interactive media. Converting these to
static form must be explicit and recorded as semantically lossy. An arbitrary
ZIP is not automatically a comic, and an image is an asset before it is a
publication. See [source acceptance](docs/source-acceptance.md) for details
and the distinction between native categories and implemented adapters.

## Parallelization to speed up downloads

When a given source provides multiple separate downloads to fetch the entire
publication (for example, Marvel and Libby OverDrive each require downloading
a series of separate images), UCD supports the use of multiple worker
threads to speed up the complete download.

Using the `--workers` (`-w`) option, you can tell UCD how many workers you
want to use. UCD will use that number of separate threads to download the
images.

For network downloads, `--workers N` overlaps up to N image fetches at once
(any positive integer, default 1). Marvel uses the same limit for a separate
cache write pool when page cache keys are distinct. Libby also uses that count
when fetching component documents.

Authentication stays sequential, and books are processed in input order. Page
order, original bytes, and the progress display stay the same. Marvel reuses
verified cached images unless `--refresh` is supplied. Use `--workers 1` for a
sequential comparison. Local CBZ imports retain their existing serial flow.

Choose a worker count for the size of the book and your connection:

- For a typical 27–36-page comic, start with `--workers 8`. Our 32-image
  Marvel issue took 13.882s with one worker and 1.191s with eight. Sixteen
  took 1.058s and 32 took 1.220s, so eight delivered nearly all the benefit.
- For a manga around 200 pages, try `--workers 16` or `--workers 32`. Our
  three-volume Libby batch (590 images total) took 116.149s with four,
  57.566s with eight, 37.134s with sixteen, and 24.087s with 32 workers.
  Larger pools substantially improved the whole download, including mapping.
- Compare elapsed time using `time` and keep `--refresh` enabled for network
  comparisons. Use `--overwrite` or separate output folders so existing CBZs
  do not cause a skip. If additional workers stop helping or requests fail,
  reduce the count.

These are starting points from single live runs on an Apple M1 Max MacBook
Pro with 32 GiB RAM. Results depend on network latency, bandwidth, and provider
behavior; CPU core count does not determine the number of concurrent requests.
The default remains one worker, and any positive count can be selected.

Keep concurrency reasonable and respect the provider's usage policies.
Excessive parallel requests to Marvel, Libby, or another service may be treated
as network abuse and lead to throttling, blocked access, or account suspension.
The absence of a worker ceiling is not permission to overwhelm a service.

## Delays when doing multiple downloads

By default, UCD waits briefly between finishing one publication and starting
the next. Use `--issue-delay SECONDS` to set this interval. `SECONDS` can be
zero or any positive number, including fractional values like 0.5 or 2.25.
The delay also applies after a failed attempt when `--continue-on-error` is
enabled, or after an issue is skipped because its output already exists. The
default delay is 1.0 seconds, but this can be changed to any positive value,
or set to 0 to disable. Examples:

- `ucd download 1 2 3 --issue-delay 1.0`: This is the default behavior
- `ucd download 1 2 3 --issue-delay 0`: Disable all delays between downloads
- `ucd download 1 2 3 --issue-delay 0.5`: Only delay for a half second.

There is no delay before the first issue or after the last.

## Try the current implementation

Requires Python 3.12 or newer. From a checkout:

```sh
python -m venv .venv
. .venv/bin/activate
python -m pip install -e '.[dev]'
ucd download --help
ucd download 'https://www.marvel.com/comics/issue/72984' --cookies cookies.txt
```

The Marvel adapter reads a Netscape-format cookie file for an authorized
Marvel session; access depends on the account and source availability.
`--output-dir` selects the destination. Multiple source arguments run in
sequence; `--quit-on-error` stops on handled failures. Bifrost metadata/assets
404 responses report an unavailable digital edition
without a traceback; other unexpected HTTP failures retain their existing
behavior.

### Reprocessing existing CBZs

```sh
ucd convert 'Example #1.cbz' --output-dir ./converted
```

Existing ComicInfo.xml or ZIP-comment metadata fills the normalized model;
missing metadata documents are prepared before export. Existing
XML, comments, image bytes, names, and archive metadata are preserved exactly
in the output. Inputs remain untouched. Normalized metadata edits are refused
until an explicit reconciliation policy is available. See
[CBZ input](docs/cbz-input.md) for acceptance, ordering, and metadata limits.

### Libby downloads

Set up your saved library card, list its existing checkouts, then download a
supported fixed-layout OverDrive Read title:

```bash
ucd init --service libby-overdrive
ucd list-loans --service libby-overdrive
ucd download --service libby-overdrive TITLE_ID --output-dir ./comics
```

`--library-card NAME` selects one saved card. If setup reports multiple
authentication forms with no matching library key, rerun `ucd init` with
`--ils-name NAME` using an advertised ILS identifier. UCD never borrows
automatically.

Other Libby formats and unsupported page mappings fail explicitly. Images
retain their exact source bytes; reading order comes from the reader spine.
The cover comes from a landmark or, when landmarks are absent, a unique TOC
entry titled `Cover`. Omitted spine linearity defaults to reading-sequence
content except for that identified cover; explicit auxiliary entries retain
their non-narrative role. RTL does not reverse spine order. Libby filenames
use the full title and always append the OverDrive title ID, for example
`Avengers, Volume 1 [Libby 12345].cbz`. Different editions with identical
titles therefore have different output paths. Older files without the ID are
left untouched and do not suppress downloads to the new filenames.

For fixed-layout Marvel collections with no landmarks, TOC cover, or spine
linearity fields, UCD infers the first component as the cover only when the
spine runs consecutively from `pages/1.xhtml` and the TOC starts at
`pages/5.xhtml` or `pages/6.xhtml`, or starts with Credits on page 2 and
an issue-numbered chapter on page 3. The capture manifest marks this choice
as inferred.

If automatic selection fails, first inspect the book in Libby.
Then use `--cover-index N` to select its zero-based spine component explicitly
(`0` selects the first component). This option accepts one Libby title per
command and overrides automatic cover selection for that invocation only:

```bash
ucd download 4455543 --service libby-overdrive --cover-index 0 -w 16
```

The selected index must exist. Layout and image validation still apply, and
other components retain their relative order and explicit auxiliary roles.
The capture records the override separately from the original source metadata.

If logical page numbering remains uncertain, a successful download reports
`(Warning: logical pagination unknown) Wrote ...` on one line. The images
are preserved in source order; detailed inference measurements are debug logs.

Downloads stop on the first failure. `--continue-on-error` processes
subsequent titles and returns a failing exit status if any title failed.
Authentication failures always stop. Existing output files are successful
skips unless `--overwrite` is supplied. CBZs are published only after writing
completes. `--output-format cbz` is the only supported output format.

Downloads show the title once and a compact image progress bar. Libby also
shows measured component-mapping progress before fetching images. Interactive
bars fit the terminal width; redirected output records each phase's start and
completion. The title appears before Libby's preliminary status line,
`Gathering metadata`, which adds a dot per setup milestone. Redirected output
gets one setup summary. Setup commands still report their steps individually.

`ucd cache where` displays the shared cache root. Use `--cache-dir PATH` or
`UCD_CACHE_DIR` to override it. Defaults are `~/Library/Caches/ucd` on macOS,
`%LOCALAPPDATA%/ucd` on Windows, and `${XDG_CACHE_HOME:-~/.cache}/ucd` on
Linux. Title IDs establish Libby cache identity; readable titles are recorded
in capture manifests. Credentials remain in the system credential store.

Libby presently fetches images on each acquisition until rendition/path
stability across sessions is verified. SHA-256 still deduplicates identical
bytes. Each fetch has its own timestamped receipt, and capture manifests
record associations and completeness. A failed acquisition retains verified
objects and receipts. Libby also retains acquired component markup, decoded
publisher bodies (including hidden text and magnification geometry), and linked
stylesheets as source objects, independent of CBZ output. A new acquisition
appends a capture; earlier captures remain unchanged. Delivery scripts and
authorization-bearing URL components are excluded from retained documents;
unchanged publication source bytes are kept exactly. A provably empty
fixed-layout page is represented by a white PNG at its source viewport,
with explicit derivation provenance; it is never silently omitted.
`--refresh` never permits
replacing an existing CBZ; use `--overwrite` for that. The old `~/.local/share/ucd/marvel` cache is left
untouched; it is not migrated automatically to the shared root.

### Reusing Marvel downloads

By default, UCD appends `[Marvel CATALOG_ID]` to issue #0 filenames, since
multiple Marvel catalog entries may share that issue number. Use
`--include-catalog-id` to append the catalog ID to **all** Marvel filenames,
including issues with nonzero numbers:

```sh
ucd download 92532 92531 --include-catalog-id -w 8
```

This prevents distinct catalog IDs with the same series and issue number from
overwriting each other. Without the flag, filenames for nonzero issues are
unchanged. `--overwrite` still applies to the resulting specific pathname.

Marvel images are retained under the shared cache root, in `marvel-unlimited`,
and reused by digital issue ID, page ID, and source rendition, even when
delivery URLs change. Metadata and the page manifest are fetched on each
import. Cached bytes are checked against their SHA-256 hash before reuse.

New image objects, asset pointers, and acquisition records are stored under
`shards/`, for example `shards/objects/a/bc/abc….png`. Earlier entries remain
readable by direct lookup at their original paths, including flat files and
prefix directories under `objects/`, `assets/`, and `acquisitions/`.

Use `ucd download SOURCE --refresh` to fetch fresh images. Add `--overwrite`
if the destination CBZ already exists; `--overwrite` alone still reuses cached
images. Refresh is needed for replacements or rendition changes that retain
the same page ID, because observed asset responses provide no revision marker.
Older original bytes and acquisition records remain stored after refresh.

Library callers can pass `cache_dir=Path(...)` and `refresh=True` to
`MarvelUnlimitedAdapter`. Existing `/tmp/ucd/marvel` downloads are not
migrated automatically because they lack verified identity mappings and fetch
records.

## Architecture and direction

The agreed architecture uses one normalized in-memory **Publication**:

```text
Input adapters -> Publication -> Transformations -> Output adapters
                       |
                  UCD Repository
               history + object storage
```

CLF remains a theoretical term for the comic-like category/model. The Python
class is `Publication`, and input adapters return it through
`get_publication()`. This is not a persistent "CLF file." See the
[roadmap](docs/roadmap.md) for migration notes and remaining architecture work.

In the target design, immutable objects are identified by hashes, independent
of filenames and formats. Source bytes remain intact; derived assets record
how they were made. The UCD Repository keeps metadata and history by default,
even for ephemeral conversions. Keeping bytes is a separate policy: a known
hash and its history can survive after temporary local bytes are discarded.
These general repository guarantees are not yet implemented by the cache.

Input and output modules communicate through Publication, avoiding a separate
converter for every pair of formats. The [adapter guide](docs/adapters.md)
explains today's extension points and the intended contract. The
[core design](docs/design.md) covers objects, assets, pages, presentation,
provenance, retention, PDF normalization, and metadata limitations.

## Toward public testing

Before inviting broader test use, we want a useful set of inputs and outputs,
a documented and tested module interface, representative fixtures, and clear
preservation/loss reports. There is no promise of all-format support or stable
pre-1.0 APIs. The [roadmap](docs/roadmap.md) connects this work to existing
issues and identifies the architecture migrations still needed.

Contributions can help establish fixture-based round trips, source acceptance
rules, and metadata fidelity as well as add adapters. Run `make check` with
the development dependencies installed; live-service tests are separate (`make
test-network`) and require suitable access.

## Development process

Follow the [UCD coding standard for text](docs/adapters.md#ucd-coding-standard-for-text).
Use `utf-8-sig` for complete UTF-8 input documents and `utf-8` for generated output.

UCD is developed with assistance from AI coding tools, including ChatGPT and
Codex. They are used for tasks such as implementation, refactoring, testing,
documentation, research, and code review.

Architecture, requirements, data-model decisions, compatibility constraints,
and acceptance of changes remain the maintainer's responsibility. AI-assisted
changes are reviewed, tested, and revised as part of the normal development
process.

Wrap Markdown prose, comments, and docstrings at 78 columns, including comment
markers. Preserve code blocks, tables, and unbreakable URLs/identifiers when
wrapping would change meaning. Python code uses the configured 100 columns.

Keep verbose pytest result lines within 80 columns, counting the module path,
test name, parameter ID, status, and progress suffix. Use short, descriptive
parameter IDs rather than automatically generated source snippets or URLs.
