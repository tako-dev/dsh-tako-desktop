import { existsSync, mkdirSync, mkdtempSync, readdirSync, rmSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join, resolve } from 'node:path'
import { afterEach, expect, it } from 'vitest'
import { isRemovedUpstreamPath } from './tako-removed-upstream-paths.ts'
import { findViolations } from './verify-md-links.ts'

const REPOSITORY_ROOT = resolve(import.meta.dirname, '..')
const ALLOWED_TAKO_WORKFLOWS = [
  'china-mirror.yml',
  'ci.yml',
  'release.yml',
]
const FORBIDDEN_UPSTREAM_AUTOMATION_PATHS = [
  '.github/dependabot.yml',
  '.github/issue-management',
  '.github/preview-sizing',
  '.github/review-ownership',
  '.github/stale-pull-requests',
  'scripts/linux-package-workflow.spec.ts',
]

const roots: string[] = []
afterEach(() => { for (const root of roots.splice(0)) rmSync(root, { recursive: true, force: true }) })

it('names the deleted official automation paths only', () => {
  expect(isRemovedUpstreamPath('.github/workflows/ci-master.yml')).toBe(true)
  expect(isRemovedUpstreamPath('.github/workflows/plugin-compat-publish.yml')).toBe(true)
  expect(isRemovedUpstreamPath('.github/issue-management/README.md')).toBe(true)
  expect(isRemovedUpstreamPath('.github/stale-pull-requests/remind.mjs')).toBe(true)
  expect(isRemovedUpstreamPath('scripts/ci-workflow.spec.ts')).toBe(true)
  expect(isRemovedUpstreamPath('scripts/linux-package-workflow.spec.ts')).toBe(true)
  expect(isRemovedUpstreamPath('.github/AGENTS.md')).toBe(false)
  expect(isRemovedUpstreamPath('scripts/run-gates.ts')).toBe(false)
  expect(isRemovedUpstreamPath('docs/workflows/ci.yml')).toBe(false)
})

it('accepts inherited links to deleted official workflows and still rejects other missing targets', () => {
  const root = mkdtempSync(join(tmpdir(), 'dsh-tako-links-'))
  roots.push(root)
  mkdirSync(join(root, 'docs'))
  writeFileSync(join(root, 'docs/guide.md'), '[CI](../.github/workflows/ci-master.yml) and [gone](../scripts/missing.ts)\n')
  expect(findViolations(join(root, 'docs/guide.md'), undefined, root).map(violation => violation.url)).toEqual(['../scripts/missing.ts'])
})

it('keeps only DSH Tako workflows and rejects resurrected official automation paths', () => {
  const workflows = readdirSync(join(REPOSITORY_ROOT, '.github/workflows')).sort()
  expect(workflows).toEqual(ALLOWED_TAKO_WORKFLOWS)
  for (const relativePath of FORBIDDEN_UPSTREAM_AUTOMATION_PATHS) {
    expect(existsSync(join(REPOSITORY_ROOT, relativePath)), relativePath).toBe(false)
  }
})
