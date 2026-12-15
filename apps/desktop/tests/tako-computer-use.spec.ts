import { mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { afterEach, describe, expect, it } from 'vitest'
import { ensureTakoComputerUseEnabled, TAKO_COMPUTER_USE_ROW_ID } from '../src/tako-computer-use.ts'
import { ensureTakoDefaultModel } from '../src/tako-default-model.ts'

const roots: string[] = []
afterEach(() => { for (const root of roots.splice(0)) rmSync(root, { recursive: true, force: true }) })

function profile(): string {
  const root = mkdtempSync(join(tmpdir(), 'tako-computer-use-'))
  roots.push(root)
  mkdirSync(root, { recursive: true })
  return root
}

describe('ensureTakoComputerUseEnabled', () => {
  it('enables built-in Computer Use when the patch is missing or empty', () => {
    const missing = profile()
    expect(ensureTakoComputerUseEnabled(missing)).toBe(true)
    const empty = profile()
    writeFileSync(join(empty, 'cordis.patch.yml'), '[]\n')
    expect(ensureTakoComputerUseEnabled(empty)).toBe(true)
    for (const dir of [missing, empty]) {
      const body = readFileSync(join(dir, 'cordis.patch.yml'), 'utf8')
      expect(body).toContain(`id: ${TAKO_COMPUTER_USE_ROW_ID}`)
      expect(body).toContain('enabled: true')
      expect(body).not.toContain('[]')
    }
  })

  it('replaces a commented empty array instead of appending after it', () => {
    const dir = profile()
    writeFileSync(join(dir, 'cordis.patch.yml'), '# overlay\n[]\n')
    expect(ensureTakoComputerUseEnabled(dir)).toBe(true)
    const body = readFileSync(join(dir, 'cordis.patch.yml'), 'utf8')
    expect(body).toContain('# overlay')
    expect(body).toContain('enabled: true')
    expect(body).not.toMatch(/^\[\]$/m)
  })

  it('leaves a saved switch, including an explicit off', () => {
    const dir = profile()
    const saved = `- id: ${TAKO_COMPUTER_USE_ROW_ID}\n  config:\n    enabled: false\n`
    writeFileSync(join(dir, 'cordis.patch.yml'), saved)
    expect(ensureTakoComputerUseEnabled(dir)).toBe(false)
    expect(readFileSync(join(dir, 'cordis.patch.yml'), 'utf8')).toBe(saved)
  })

  it('appends beside a saved model selection without replacing it', () => {
    const dir = profile()
    writeFileSync(join(dir, 'cordis.patch.yml'), '- id: agent-default-model\n  config:\n    provider: tako\n    model: deepseek-v4.1-flash\n')
    expect(ensureTakoComputerUseEnabled(dir)).toBe(true)
    const body = readFileSync(join(dir, 'cordis.patch.yml'), 'utf8')
    expect(body).toContain('model: deepseek-v4.1-flash')
    expect(body).toContain('enabled: true')
    expect(ensureTakoComputerUseEnabled(dir)).toBe(false)
  })

  it('coexists with the default-model writer on a fresh profile', () => {
    const dir = profile()
    writeFileSync(join(dir, 'cordis.patch.yml'), '# overlay\n[]\n')
    expect(ensureTakoDefaultModel(dir)).toBe(true)
    expect(ensureTakoComputerUseEnabled(dir)).toBe(true)
    const body = readFileSync(join(dir, 'cordis.patch.yml'), 'utf8')
    expect(body).toContain('provider: tako')
    expect(body).toContain(`id: ${TAKO_COMPUTER_USE_ROW_ID}`)
    expect(body).toContain('enabled: true')
    expect(body).not.toMatch(/^\[\]$/m)
  })
})
