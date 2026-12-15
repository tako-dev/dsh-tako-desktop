/** Desktop-only omissions from already installed production npm packages. */

/**
 * Identify build, diagnostic, other-platform and packer-skipped files omitted from the immutable Desktop runtime.
 * Unrecognized assets and target runtime binaries are retained. Paths name the copied
 * node_modules tree, including nested package containers.
 * @param path - Path relative to the production node_modules directory.
 * @param target - Platform and architecture of the Electron Node runtime.
 * @param officeEngine - Engine selected from the installed kit manifest.
 * @returns Omission reason, or undefined when the entry must be copied.
 */
export function desktopRuntimeFileExclusion(
  path: string, target: { platform: NodeJS.Platform; arch: string }, officeEngine: string,
): string | undefined {
  const parts = path.split(/[\\/]/u)
  if (parts.some(part => ['.bin', '.pnpm', '.modules.yaml', '.pnpm-workspace-state-v1.json'].includes(part))) {
    return 'package-manager metadata'
  }
  const file = parts.at(-1)!
  if (/\.(?:[cm]?[jt]s|css)\.map$/u.test(file)) return 'source map'
  if (/\.d\.[cm]?ts$/u.test(file)) return 'TypeScript declaration'
  if (/\.tsbuildinfo$/u.test(file)) return 'TypeScript build cache'
  // The ASAR pack walk skips these names unconditionally, so the sealed inventory must not contain them.
  if (file === '.gitkeep') return 'empty-directory placeholder'
  if (file === '.DS_Store') return 'Finder metadata'
  const packageParts = parts.slice(parts.lastIndexOf('node_modules') + 1)
  const nameParts = packageParts[0]?.startsWith('@') ? 2 : 1
  const name = packageParts.slice(0, nameParts).join('/')
  if (target.platform === 'linux' && target.arch === 'x64' && ['sharp', '@img/sharp-linux-x64', '@img/sharp-libvips-linux-x64'].includes(name)) {
    return 'replaced by the Linux Electron sharp distribution'
  }
  const entry = packageParts.slice(nameParts).join('/')
  if (name.startsWith('@deepseek-ai/libreoffice-kit-')) {
    if (name !== `@deepseek-ai/libreoffice-kit-${officeEngine}`) return 'LibreOffice other platform'
  }
  if (name === 'fs-ext' && /^build\/(?:Release|Debug)\/(?:obj(?:\/|$)|fs_ext\.(?:exp|lib|pdb|iobj|ipdb)$)/u.test(entry)) {
    return 'fs-ext compiler output'
  }
  if (name === 'fs-ext' && /^build\/(?:binding\.sln|config\.gypi|fs_ext\.vcxproj(?:\.filters)?)$/u.test(entry)) {
    return 'fs-ext build configuration'
  }
  if (name === '@mixmark-io/domino' && (entry === 'test' || entry.startsWith('test/'))) return 'Domino test fixtures'
  if (name === '@mixmark-io/domino' && (entry === '.yarn' || entry.startsWith('.yarn/'))) return 'Domino development tooling'
  if (name === 'node-pty') {
    // ConPTY sources are keyed by the Windows build they target, so a packaged tree only ever runs one of them.
    const conpty = /^third_party\/conpty(?:\/[^/]+)*?\/(win10-[^/]+)(?:\/|$)/u.exec(entry)
    const ownPlatform = target.platform === 'win32' ? `win10-${target.arch}` : undefined
    if (conpty !== null && conpty[1] !== ownPlatform) return 'node-pty ConPTY for another platform'
  }
  // Package readmes and their translation records are documentation, never packaged runtime input.
  const packageEntry = parts.slice(parts.lastIndexOf('node_modules') + 1 + nameParts)
  if (packageEntry.length === 1 && (/^README(?:\.[\w-]+)*\.md$/u.test(entry) || entry.endsWith('.i18n.yaml'))) {
    return 'package documentation'
  }
  if (name === 'node-pty' && entry.startsWith('prebuilds/')) {
    const platform = packageParts[nameParts + 1]
    if (platform !== undefined && platform !== `${target.platform}-${target.arch}`) return 'node-pty other platform'
    if (file.endsWith('.pdb')) return 'node-pty debug symbols'
  }
  if (name === '@koromix/koffi-win32-x64' && entry === 'win32_x64/koffi.lib') return 'Koffi import library'
  return undefined
}
