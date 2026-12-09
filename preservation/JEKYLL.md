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
