# 国内下载通道

[English](china-download.md) | 中文

每个已发布的版本都由 [release.yml](../../.github/workflows/release.yml) 中的 `china-mirror` 任务在 GitHub Actions 内直接上传到 Cloudflare R2（经由 `dl.lven.asia` 多吉云 OSS 镜像回源与 CDN 分发）。下载页、Tako Switch 和更新工具如需国内可达的下载地址，统一使用 `dl.lven.asia` 路径及 `latest.json` 清单，不再依赖自建下载镜像机。

## latest.json 契约

请求 `https://dl.lven.asia/apps/dsh-tako/latest.json`。它仅在双端安装包完成 R2 上传并在 `dl.lven.asia` 端到端验活通过后，才双源写入 Cloudflare R2 与多吉云 OSS 并触发多吉云 CDN URL 刷新，因此始终描述已在 `dl.lven.asia` 验证通过的最新版本。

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

| 字段 | 含义 |
|---|---|
| `tag` / `version` | 已发布版本的 Git tag 与裸版本号 |
| `sources.cdn.baseUrl` | 国内 CDN 基础前缀（`https://dl.lven.asia/apps/dsh-tako`） |
| `sources.github.baseUrl` | GitHub `releases/download/<tag>` 前缀 |
| `assets[].platform` | 平台目录名（`macos-arm64`、`windows-x64`） |
| `assets[].role` | `mac-arm64` 或 `win-x64` |
| `assets[].url` / `githubUrl` | 国内 CDN 与 GitHub Releases 的直链下载地址 |
| `assets[].sha256` | 取自 `SHA256SUMS.txt` 的 SHA-256 |
| `assets[].size` | 已在 `dl.lven.asia` 验证的精确字节数 |

消费方应对国内用户选用 `url`（`dl.lven.asia`）、其他用户选用 `githubUrl`，两者可互为回退。应用内自动更新继续读取 GitHub Releases 上的 `stable*.yml` / `latest*.yml`。

## dl.lven.asia 上的目录布局

- `apps/dsh-tako/macos-arm64/<version>/DSH-Tako-<version>-mac-arm64.dmg`（未签名 macOS 构建为 `-unsigned.dmg`）— 与 GitHub Release 字节一致的 macOS 安装包，上传至 R2 并由多吉云 OSS 镜像回源，缓存头为 `Cache-Control: public, max-age=31536000, immutable`。
- `apps/dsh-tako/windows-x64/<version>/DSH-Tako-<version>-win-x64.exe` — 与 GitHub Release 字节一致的 Windows 安装包，上传至 R2 并由多吉云 OSS 镜像回源，缓存头为 `Cache-Control: public, max-age=31536000, immutable`。
- `apps/dsh-tako/latest.json` — 上述清单，仅在双端安装包通过 `dl.lven.asia` 现网校验后双源写入 R2 与多吉云 OSS，并通过多吉云 CDN URL 刷新接口刷新边缘缓存。若远端清单已指向更新版本，同步会拒绝回写，除非显式加 `--force-older`，因此重跑旧 tag 的流水线不会静默回退下载通道。

## 运维

- 同步直接在 GitHub Actions 中通过 [dsh-cdn-sync.py](../../apps/desktop/scripts/dsh-cdn-sync.py) 执行，接入 [release.yml](../../.github/workflows/release.yml)（`china-mirror` 任务）和 [china-mirror.yml](../../.github/workflows/china-mirror.yml)（`workflow_dispatch` 补传工作流），默认运行节点由 `vars.CDN_SYNC_RUNNER || 'ubuntu-latest'` 控制，不经由 SSH 或独立下载镜像机。
- 上传前任务会下载 GitHub Release 资产并按 `SHA256SUMS.txt` 全量校验（`sha256sum -c SHA256SUMS.txt`，且 `dsh-cdn-sync.py` 内部再次逐文件校验 SHA-256）。
- 国内 CDN 任务所需仓库 secrets 与 `tako-dev/tako-switch` 共用同一套命名：`R2_BUCKET`、`R2_ENDPOINT_URL`、`R2_ACCESS_KEY_ID`、`R2_SECRET_ACCESS_KEY`、`DOGE_ACCESS_KEY`、`DOGE_SECRET_KEY`、`DOGE_OSS_BUCKET`。默认大体积不可变安装包仅上传至 R2 并由多吉云 OSS 镜像回源（若在大陆/香港自托管 runner 上需双源直传安装包可显式传入 `--upload-binaries-to-doge`），而 `apps/dsh-tako/latest.json` 双源直传、多吉云 CDN URL 刷新与旧版本清理均要求 R2 与多吉云两个目标齐全（`--require r2 --require doge`）。
- 翻转 `apps/dsh-tako/latest.json` 前，`dsh-cdn-sync.py --verify` 会先对 `dl.lven.asia` 上的每个安装包地址逐项执行 HTTP `HEAD 200`（核对 `Content-Length`）、HTTP `Range` `206`（核对 `Content-Range` 与返回字节数）及完整下载 SHA-256 校验（与 `SHA256SUMS.txt` 一致，同时预热多吉云镜像回源）；仅在安装包全部验活后才双源写入 `apps/dsh-tako/latest.json`、提交多吉云 CDN URL 刷新并校验 `latest.json` 源站一致性，任一项失败都会使任务失败且不会提前翻转清单。
- 验证全部通过后，`dsh-cdn-sync.py` 会在 R2 与多吉云 OSS 两个存储桶中清理 `apps/dsh-tako/<platform>/` 下的旧版本目录，保留最新 2 个语义版本并始终保护当前发布版本。
- 漏同步或需对已发布 tag 补传时，无需重新构建，直接在 Actions 页面以 `workflow_dispatch` 运行 [china-mirror.yml](../../.github/workflows/china-mirror.yml) 并填入目标 tag。仅当有意将 `apps/dsh-tako/latest.json` 回退到旧 tag 时才勾选 `force_older`。
