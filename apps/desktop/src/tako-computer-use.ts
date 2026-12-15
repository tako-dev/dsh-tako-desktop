/**
 * Turn built-in Computer Use on for a profile that has never chosen.
 * Writes `ui-cua.enabled: true` into the profile patch when the row is
 * absent. A saved `enabled: false` (or any other saved value) is left alone,
 * so an upgrade does not reopen a switch the user closed.
 */
import { existsSync, readFileSync, writeFileSync } from 'node:fs'
import { join } from 'node:path'

export const TAKO_COMPUTER_USE_ROW_ID = 'ui-cua'
const SNIPPET = `- id: ${TAKO_COMPUTER_USE_ROW_ID}
  name: '@deepseek-ai/dsh-cua'
  config:
    enabled: true
`

/**
 * Enable built-in Computer Use when the profile patch has no `ui-cua` row.
 * @returns whether the file changed.
 */
export function ensureTakoComputerUseEnabled(profileDir: string): boolean {
  const path = join(profileDir, 'cordis.patch.yml')
  const body = existsSync(path) ? readFileSync(path, 'utf8') : ''
  if (new RegExp(`^- id: ${TAKO_COMPUTER_USE_ROW_ID}\\b`, 'm').test(body)) return false
  const trimmed = body.trim()
  // initProfile writes comments plus `[]`. Replacing that empty array keeps
  // the comments; appending after `[]` is invalid YAML.
  if (trimmed === '' || trimmed === '[]' || /^\s*\[\]\s*$/m.test(body)) {
    const replaced = body.replace(/^\s*\[\]\s*$/m, SNIPPET.trimEnd())
    const next = replaced === body ? SNIPPET : replaced.endsWith('\n') ? replaced : `${replaced}\n`
    writeFileSync(path, next, { mode: 0o600 })
    return true
  }
  const next = `${body.endsWith('\n') ? body : `${body}\n`}${SNIPPET}`
  writeFileSync(path, next, { mode: 0o600 })
  return true
}
