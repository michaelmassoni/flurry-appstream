# flurry-appstream

AppStream data (app names, icons, screenshots, descriptions, categories and launchers) for the packages of a NixOS channel, generated from the binary cache every week. It's made for [Flurry](https://github.com/michaelmassoni/flurry), but it's a standard swcatalog any AppStream client can read. Each component names its nixpkgs attribute in `<pkgname>`.

## Download

The newest catalog for `nixos-unstable` is always at:

```
https://github.com/michaelmassoni/flurry-appstream/releases/latest/download/swcatalog-nixos-unstable.tar.zst
```

Each release holds the tarball and a `manifest.json` with the nixpkgs revision, the date, the counts and the tarball's sha256. The tarball unpacks to `swcatalog/`:

- `xml/nixos-unstable.xml.gz`: the components, with `origin="nixos-unstable"`.
- `icons/nixos-unstable/{48x48,64x64,128x128}[@2]/`: the cached icons, in PNG.

Screenshots stay links to where the app's own metainfo points.

## How it works

No nixpkgs evaluation and no Nix store are involved. Everything comes from `channels.nixos.org` and `cache.nixos.org`:

1. **Channel.** `git-revision`, `store-paths.xz` (every store path Hydra built) and `packages.json.br` (every attribute's `name`). A store path is linked to attributes by name. Attributes in library package sets (`python3Packages` and the like) only count when nothing else has the name.
2. **Scan.** Each store path's `.ls` listing (a few KB) tells whether it has `share/applications`, `share/metainfo` or `share/appdata`. Verdicts are kept between runs.
3. **Extract.** The listing gives every file's offset in the package's archive (NAR), so the generator streams the archive and slices out just the desktop files, metainfo and icons. It stops at the last file it needs and stores nothing else. Symlinks are followed through the listings, including into other store paths (wrappers pointing into `-unwrapped` and the like).
4. **Compose.** `appstreamcli compose` does the AppStream work: merging desktop files with metainfo, picking and scaling icons, validating. Apps that only have a desktop file get a minimal metainfo made from it: name, summary, icon, categories and launcher, but no description. Small, XPM and `pixmaps/` icons are converted to PNG at 64×64 first, since compose won't read them.
5. **Merge.** One catalog for the channel, with each component repeated for every attribute that builds it.

Results are cached by store path name (e.g. `loupe-51.0`), not hash. Mass rebuilds change every hash, but an app's metadata only changes when its version does, so a weekly run only downloads the apps that were updated.

Unfree packages aren't on the binary cache, so they aren't here. Flurry fills those in from Flathub.

## Running it

```bash
nix run github:michaelmassoni/flurry-appstream -- --channel nixos-unstable --state state --out dist
```

- `--state` is the cache between runs.
- `--only REGEX` or `--sample N` limit a test run to some store paths.
- `--time-limit MINUTES` stops starting new packages after that long and exits with code 2. Progress is kept, so the next run carries on.

A first run with an empty state downloads around 50 GB of archives, at most (it stops early in most of them). A weekly run downloads a small fraction of that.

```bash
nix develop        # Python, appstreamcli, pytest, ruff
pytest
```

## Licence

The generator is GPL-3.0-or-later. Each component keeps the `metadata_license` its app gives it. Components made from desktop files alone are CC0-1.0.
