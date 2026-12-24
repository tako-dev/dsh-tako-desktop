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
  'runs-on'?: string
  steps: WorkflowStep[]
}

interface WorkflowFile {
  jobs: Record<string, WorkflowJob>
}

const FORBIDDEN_LEGACY_TOKENS = [
  'DSH_CN_SSH_KEY',
  'DSH_CN_HOST',
  'DSH_CN_HOST_KEY',
  'dsh-dl.shiroha.tech',
  '/srv/dsh-dl',
  'dsh-oss-sync.py',
  'dsh-oss-verify.py',
  'dsh-tako-prune.py',
  'dsh-tako-dl',
]

const REQUIRED_CDN_SECRETS = [
  'R2_BUCKET',
  'R2_ENDPOINT_URL',
  'R2_ACCESS_KEY_ID',
  'R2_SECRET_ACCESS_KEY',
  'DOGE_ACCESS_KEY',
  'DOGE_SECRET_KEY',
  'DOGE_OSS_BUCKET',
]

describe('China CDN release sync (dl.lven.asia)', () => {
  it('passes the Python unit tests for dsh-cdn-sync.py', () => {
    const output = execFileSync(
      'python3',
      [join(APP_ROOT, 'scripts/test-dsh-cdn-sync.py'), '-v'],
      { cwd: REPOSITORY_ROOT, encoding: 'utf8', stdio: ['ignore', 'pipe', 'pipe'] },
    )
    expect(output).toBeTypeOf('string')
  })

  it('publishes directly to dl.lven.asia in both workflows with zero legacy SSH or OSS mirror references', () => {
    const releaseRaw = readFileSync(join(REPOSITORY_ROOT, '.github/workflows/release.yml'), 'utf8')
    const mirrorRaw = readFileSync(join(REPOSITORY_ROOT, '.github/workflows/china-mirror.yml'), 'utf8')

    for (const token of FORBIDDEN_LEGACY_TOKENS) {
      expect(releaseRaw, `release.yml must not reference ${token}`).not.toContain(token)
      expect(mirrorRaw, `china-mirror.yml must not reference ${token}`).not.toContain(token)
    }

    const release = load(releaseRaw) as WorkflowFile
    const mirror = load(mirrorRaw) as WorkflowFile
    const releaseJob = release.jobs['china-mirror']!
    const mirrorJob = mirror.jobs.mirror!
    const expectedRunner = "${{ vars.CDN_SYNC_RUNNER || 'ubuntu-latest' }}"
    expect(releaseJob['runs-on']).toBe(expectedRunner)
    expect(mirrorJob['runs-on']).toBe(expectedRunner)

    const releaseSteps = releaseJob.steps
    const mirrorSteps = mirrorJob.steps

    // Keep all post-checkout steps byte-identical between release.yml and china-mirror.yml.
    expect(mirrorSteps.slice(1)).toEqual(releaseSteps.slice(1))

    const downloadStep = releaseSteps.find(step => step.name === 'Download and verify published release assets')
    expect(downloadStep?.run).toContain('rm -rf "$RUNNER_TEMP/mirror"')
    expect(downloadStep?.run).toContain('sha256sum -c SHA256SUMS.txt')

    const syncStep = releaseSteps.find(step => step.name === 'Publish and verify installers on dl.lven.asia')
    expect(syncStep).toBeDefined()
    expect(syncStep!.if).toBeUndefined()
    expect(syncStep!.run).toContain('apps/desktop/scripts/dsh-cdn-sync.py')
    expect(syncStep!.run).toContain('--require r2')
    expect(syncStep!.run).toContain('--require doge')
    expect(syncStep!.run).toContain('--verify')

    const envValues = Object.values(syncStep!.env ?? {}).join('\n')
    for (const secret of REQUIRED_CDN_SECRETS) {
      expect(envValues, `sync step env must wire secrets.${secret}`).toContain(`secrets.${secret}`)
    }

    const cleanupStep = releaseSteps.find(step => step.name === 'Clean temporary release assets')
    expect(cleanupStep?.if).toBe('always()')
    expect(cleanupStep?.run).toContain('rm -rf "$RUNNER_TEMP/mirror"')
  })
})
