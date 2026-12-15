/** Resolved fields required to embed a generic HTTPS macOS updater feed. */
export interface MacOSGenericAppUpdateFeed {
  readonly publicUrl: string
  readonly channel?: 'nightly' | 'stable' | 'develop'
}

/** Resolved fields required to embed a GitHub Releases macOS updater feed (DSH Tako). */
export interface MacOSGitHubAppUpdateFeed {
  readonly provider: 'github'
  readonly owner: string
  readonly repo: string
  readonly channel?: 'nightly' | 'stable'
}

/** Resolved fields required to embed a macOS updater feed. */
export type MacOSAppUpdateFeed = MacOSGenericAppUpdateFeed | MacOSGitHubAppUpdateFeed

/** Packaged electron-updater configuration for macOS. */
export type MacOSAppUpdateConfig = {
  readonly provider: 'generic'
  readonly url: string
  readonly channel: 'nightly' | 'stable' | 'develop'
  readonly updaterCacheDirName: string
} | {
  readonly provider: 'github'
  readonly owner: string
  readonly repo: string
  readonly channel: 'nightly' | 'stable'
  readonly updaterCacheDirName: string
}

/** Resolve the one generic or GitHub macOS feed from the final electron-builder configuration. */
export function resolveMacOSAppUpdateFeed(publish: unknown): MacOSAppUpdateFeed

/** Create the electron-updater configuration embedded before code signing. */
export function createMacOSAppUpdateConfig(
  update: MacOSAppUpdateFeed,
  updaterCacheDirName: string,
): MacOSAppUpdateConfig

/** Write the updater configuration into an assembled App before signing. */
export function writeMacOSAppUpdateConfig(
  resourcesDir: string,
  update: MacOSAppUpdateFeed,
  updaterCacheDirName: string,
): Promise<void>

/** Verify the updater configuration inside an assembled macOS App. */
export function verifyMacOSAppUpdateConfig(
  appPath: string,
  update: MacOSAppUpdateFeed,
  updaterCacheDirName?: string,
): Promise<void>
