import { execFileSync } from 'node:child_process'
import { readFileSync } from 'node:fs'
import { join, resolve } from 'node:path'
import { load } from 'js-yaml'
import { describe, expect, it } from 'vitest'

const APP_ROOT = resolve(import.meta.dirname, '..')
const REPOSITORY_ROOT = resolve(APP_ROOT, '..', '..')

interface WorkflowStep {
  name?: string
  uses?: string
  run?: string
  if?: string
  with?: Record<string, string | boolean>
  env?: Record<string, string>
}

interface WorkflowJob {
  steps: WorkflowStep[]
}

interface WorkflowFile {
  jobs: Record<string, WorkflowJob>
}

describe('China mirror release pruning', () => {
  it('passes the Python unit tests for dsh-tako-prune.py', () => {
    const output = execFileSync(
      'python3',
      [join(APP_ROOT, 'scripts/test-dsh-tako-prune.py'), '-v'],
      { cwd: REPOSITORY_ROOT, encoding: 'utf8', stdio: ['ignore', 'pipe', 'pipe'] },
    )
    expect(output).toBeTypeOf('string')
  })

  it('prunes the mainland mirror after OSS verification in both workflows without touching the OSS sync script contract', () => {
    const release = load(readFileSync(join(REPOSITORY_ROOT, '.github/workflows/release.yml'), 'utf8')) as WorkflowFile
    const mirror = load(readFileSync(join(REPOSITORY_ROOT, '.github/workflows/china-mirror.yml'), 'utf8')) as WorkflowFile

    const releaseSteps = release.jobs['china-mirror']!.steps
    const mirrorSteps = mirror.jobs.mirror!.steps

    // Keep all post-checkout steps byte-identical between release.yml and china-mirror.yml.
    expect(mirrorSteps.slice(1)).toEqual(releaseSteps.slice(1))

    const checkSyncIdx = releaseSteps.findIndex(step => step.name === 'Check the installed OSS sync script')
    const verifyIdx = releaseSteps.findIndex(step => step.name === 'Verify the OSS channel and latest.json contract')
    const pruneIdx = releaseSteps.findIndex(step => step.name === 'Prune old releases on China mirror')
    const ossDryRunIdx = releaseSteps.findIndex(step => step.name === 'Dry-run OSS old-release prune')

    expect(checkSyncIdx).toBeGreaterThan(-1)
    expect(verifyIdx).toBeGreaterThan(checkSyncIdx)
    expect(pruneIdx).toBeGreaterThan(verifyIdx)
    expect(ossDryRunIdx).toBeGreaterThan(pruneIdx)

    const pruneStep = releaseSteps[pruneIdx]!
    expect(pruneStep.if).toBeUndefined()
    expect(pruneStep.run).toContain('apps/desktop/scripts/dsh-tako-prune.py')
    expect(pruneStep.run).toContain('--data-dir /srv/dsh-dl/data')
    expect(pruneStep.run).toContain('--keep 2')
    expect(pruneStep.run).toContain('--protect-version')
    expect(pruneStep.run).toContain('--apply')
    expect(pruneStep.run).not.toContain('--oss-apply')

    const ossDryRunStep = releaseSteps[ossDryRunIdx]!
    expect(ossDryRunStep.if).toBeUndefined()
    expect(ossDryRunStep.run).toContain('apps/desktop/scripts/dsh-tako-prune.py')
    expect(ossDryRunStep.run).toContain('--skip-local')
    expect(ossDryRunStep.run).toContain('--keep 2')
    expect(ossDryRunStep.run).toContain('--prune-oss')
    expect(ossDryRunStep.run).not.toContain('--oss-apply')
  })
})
