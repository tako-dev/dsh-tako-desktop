# China download channel

English | [中文](china-download.zh.md)

Every published release is uploaded directly from GitHub Actions to the shared China CDN origin behind `dl.lven.asia` (Cloudflare R2 and DogeCloud OSS/CDN) by the `china-mirror` job in [release.yml](../../.github/workflows/release.yml). Download pages, Tako Switch, and update tools that need a mainland-friendly source consume the `dl.lven.asia` paths and `latest.json` manifest instead of relying on a standalone download host.

## latest.json contract

Fetch `https://dl.lven.asia/apps/dsh-tako/latest.json`. It is rewritten after each release's installer uploads complete on both Cloudflare R2 and DogeCloud OSS, followed by a DogeCloud CDN URL refresh, so it describes the newest release verified on `dl.lven.asia`.

```json
{
  "tag": "v0.1.64",
  "version": "0.1.64",
  "githubReleaseUrl": "https://github.com/tako-dev/dsh-tako-desktop/releases/tag/v0.1.64",
  "sources": {
    "cdn":    { "label": "cn",     "baseUrl": "https://dl.lven.asia/apps/dsh-tako" },
    "github": { "label": "global", "baseUrl": "https://github.com/tako-dev/dsh-tako-desktop/releases/download/v0.1.64" }
  },
  "assets": [
    {
      "name": "DSH-Tako-0.1.64-mac-arm64.dmg",
      "platform": "macos-arm64",
      "role": "mac-arm64",
      "url": "https://dl.lven.asia/apps/dsh-tako/macos-arm64/0.1.64/DSH-Tako-0.1.64-mac-arm64.dmg",
      "githubUrl": "https://github.com/tako-dev/dsh-tako-desktop/releases/download/v0.1.64/DSH-Tako-0.1.64-mac-arm64.dmg",
      "sha256": "b6b96800…",
      "size": 296846160
    },
    {
      "name": "DSH-Tako-0.1.64-win-x64.exe",
      "platform": "windows-x64",
      "role": "win-x64",
      "url": "https://dl.lven.asia/apps/dsh-tako/windows-x64/0.1.64/DSH-Tako-0.1.64-win-x64.exe",
      "githubUrl": "https://github.com/tako-dev/dsh-tako-desktop/releases/download/v0.1.64/DSH-Tako-0.1.64-win-x64.exe",
      "sha256": "1e4a5913…",
      "size": 343962082
    }
  ],
  "generatedBy": "dsh-cdn-sync.py"
}
```

| Field | Meaning |
|---|---|
| `tag` / `version` | Git tag and bare version of the published release |
| `sources.cdn.baseUrl` | China CDN base prefix (`https://dl.lven.asia/apps/dsh-tako`) |
| `sources.github.baseUrl` | GitHub `releases/download/<tag>` prefix |
| `assets[].platform` | Target platform directory (`macos-arm64`, `windows-x64`) |
| `assets[].role` | `mac-arm64` or `win-x64` |
| `assets[].url` / `githubUrl` | Direct download URLs for the China CDN and GitHub Releases |
| `assets[].sha256` | SHA-256 from `SHA256SUMS.txt` |
| `assets[].size` | Exact byte length verified on `dl.lven.asia` |

Consumers should pick `url` (`dl.lven.asia`) for China users and `githubUrl` otherwise, and may fall back between them. In-app automatic updates continue to read `stable*.yml` / `latest*.yml` from GitHub Releases.

## Layout on dl.lven.asia

- `apps/dsh-tako/macos-arm64/<version>/DSH-Tako-<version>-mac-arm64.dmg` (or `-unsigned.dmg` for unsigned macOS runs) — byte-identical copy of the GitHub Release macOS installer, cached with `Cache-Control: public, max-age=31536000, immutable`.
- `apps/dsh-tako/windows-x64/<version>/DSH-Tako-<version>-win-x64.exe` — byte-identical copy of the GitHub Release Windows installer, cached with `Cache-Control: public, max-age=31536000, immutable`.
- `apps/dsh-tako/latest.json` — the manifest above, written only after both installers succeed and refreshed via the DogeCloud CDN URL refresh API. The sync refuses to overwrite a manifest that names a newer version unless `--force-older` is passed, so re-running an older tag cannot silently regress the channel.

## Operation

- Sync runs directly in GitHub Actions via [dsh-cdn-sync.py](../../apps/desktop/scripts/dsh-cdn-sync.py) in [release.yml](../../.github/workflows/release.yml) (`china-mirror` job) and [china-mirror.yml](../../.github/workflows/china-mirror.yml) (`workflow_dispatch` repair workflow). There is no SSH hop or standalone mirror server.
- Before uploading, the job downloads the GitHub Release assets and verifies every file against `SHA256SUMS.txt` (`sha256sum -c SHA256SUMS.txt`, plus per-asset SHA-256 verification inside `dsh-cdn-sync.py`).
- Repository secrets required for the China CDN job match `tako-dev/tako-switch`: `R2_BUCKET`, `R2_ENDPOINT_URL`, `R2_ACCESS_KEY_ID`, `R2_SECRET_ACCESS_KEY`, `DOGE_ACCESS_KEY`, `DOGE_SECRET_KEY`, and `DOGE_OSS_BUCKET`. Both R2 and DogeCloud OSS targets are required (`--require r2 --require doge`).
- After upload and DogeCloud CDN URL refresh, `dsh-cdn-sync.py --verify` checks every published `dl.lven.asia` installer URL for HTTP `HEAD 200` with matching `Content-Length`, HTTP `Range` `206` with matching `Content-Range`, and full-body SHA-256 matching `SHA256SUMS.txt`, plus `apps/dsh-tako/latest.json` origin consistency. Any failure fails the job.
- After verification passes, `dsh-cdn-sync.py` prunes older version directories under `apps/dsh-tako/<platform>/` on each synced bucket, retaining the newest two semantic versions and always keeping the version being published.
- To repair or re-sync an already-published tag without rebuilding, run [china-mirror.yml](../../.github/workflows/china-mirror.yml) via `workflow_dispatch` with the target tag. Enable `force_older` only when intentionally rolling `apps/dsh-tako/latest.json` back to an older tag.
