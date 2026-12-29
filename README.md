# archiveScrapers

A provider package for [Prism](https://github.com/Goldenfreddy0703/repository.prism) (and Seren) that scrapes the [Internet Archive](https://archive.org) for movies and TV episodes. It uses the same package format as a4kScrapers.

## Providers

| Provider | Type | What it returns |
|---|---|---|
| `archiveorg` | torrent | A magnet built from each item's official `_archive.torrent` info-hash. archive.org web-seeds these torrents. Prism cache-checks them against your debrid service. |
| `archiveorg_direct` | direct | A plain HTTPS link to the video file on archive.org. Plays straight away with no debrid. From a pack, only the requested episode is returned. |

## Install

1. Download `archiveScrapers-<version>.zip` from the [Releases](../../releases) page.
2. In Prism go to Tools > Providers > Manage Provider Packages > Install Package > Browse and pick the zip.
3. Make sure `ARCHIVEORG` and `ARCHIVEORG_DIRECT` are enabled in the provider list.

## Fallback mode

By default archiveScrapers only steps in when nothing else works. Both providers wait until every other provider (a4kScrapers, cloud, direct and so on) has finished. If any of them found a source that survives your Prism filters, archive.org is skipped and never appears in the source list. If they found nothing, archive.org is searched and its results are shown.

To always search archive.org alongside the other providers, set `FALLBACK_ONLY = False` near the top of `providerModules/archiveScrapers/core.py`. Prism sorts by your own sort settings, so a provider can't force its results to the bottom of the list.

## How it works

- Searches archive.org's `advancedsearch` API (movies mediatype, most downloaded first) for the title and any aliases.
- Drops trailers, reviews, clips, remakes from other years and different episodes or seasons.
- Reads each candidate's metadata to find its torrent info-hash and its video files, and picks the highest-resolution file.
- Episodes are matched as `S01E05`, `S 01 E 05`, `1x05`, `Season 1/Episode 05`, or by episode title. Season packs and complete-series items are only returned if the requested episode is really inside them.

archive.org mostly has public-domain and older material, so expect classics rather than new releases. Seed counts always show 1 because archive.org seeds the torrents itself.

## Layout

```
meta.json
providers/archiveScrapers/en/torrent/archiveorg.py
providers/archiveScrapers/en/direct/archiveorg_direct.py
providerModules/archiveScrapers/core.py     shared search and matching code
```

## Building the zip

```
zip -r archiveScrapers-1.2.1.zip meta.json README.md LICENSE providers providerModules
```

## License

MIT

## Updating

`meta.json` carries `remote_meta` and `update_directory`, so a package installed from a
zip is still picked up by Prism's *Check for updates* (Tools > Providers). Prism compares
the installed version with `meta.json` on `main` and downloads
`dist/archiveScrapers-<version>.zip`.

Releasing: bump `version` in `meta.json`, run `scripts/build.sh`, commit the new zip in
`dist/` and push to `main`. Installs older than 1.2.1 have no update URL, so install 1.2.1
once by hand; after that updates come through Prism.
