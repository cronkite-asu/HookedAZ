# HookedAZ pinned Jekyll build

Use Ruby 3.4.13, Bundler 4.1.0, Jekyll 4.4.1, and Python 3.11 or later.
From the repository root:

```sh
bundle install
python3 preservation/render_jekyll.py
```

Jekyll stages the verified publication tree in `publication/` using
`preservation/jekyll.yml`. The builder compares every path and SHA-256 with
`preservation/jekyll-primary.sha256` before promoting the 529-file output
to `.preservation-artifacts/jekyll-candidate/`. Only that candidate is
intended for release.

The historical Jekyll templates remain at the repository root. Build the
archive with the command above to preserve its verified publication bytes.

For a guarded release, run the existing preservation validator against the
Jekyll candidate and the verified original 527-object baseline. See the
[preservation README](README.md) for the original baseline requirements and
[guarded operations](operations/README.md) for release preparation.

## Prepare an S3 release

Run from the repository root after installing the pinned bundle.
Select `live` using `HOOKEDAZ_S3_TARGET`. The fixed S3 locations and expected
object counts are recorded in `preservation/site.json`.

```sh
export HOOKEDAZ_S3_TARGET=live
python3 preservation/aws_backup.py capture
python3 preservation/aws_backup.py verify
python3 preservation/render_jekyll.py
python3 preservation/prepare_change_set.py verify
```

The capture downloads a local inventory and records current source version
IDs. The proposal compares the verified Jekyll candidate with that capture.
Review proposed uploads, SHA-256 hashes, prior versions, metadata, tags, and
retained destination-only keys in
`.preservation-artifacts/publishing/$HOOKEDAZ_S3_TARGET/reports/change-set.json`.
New candidate keys require a separately reviewed addition plan. Every
proposal contains zero deletions. An empty proposal requires no deployment.

The workflow makes read-only AWS calls. Before applying a separately
approved proposal, verify a timestamped DataSync backup, recheck for drift,
preserve metadata and tags, and verify the uploaded objects and public URLs.
