import { execSync } from 'node:child_process'
import fs from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'

const here = path.dirname(fileURLToPath(import.meta.url))
const frontendRoot = path.resolve(here, '..')
const repoRoot = path.resolve(frontendRoot, '..')
const distDir = path.join(frontendRoot, 'dist')

function gitSha() {
  try {
    return execSync('git rev-parse HEAD', {
      cwd: repoRoot,
      encoding: 'utf8',
      stdio: ['ignore', 'pipe', 'ignore'],
    }).trim()
  } catch {
    return 'unknown'
  }
}

if (!fs.existsSync(distDir)) {
  console.error('frontend/dist missing; run vite build first')
  process.exit(1)
}

const sha = gitSha()
const builtAt = new Date().toISOString()
const buildId = `${sha.slice(0, 12)}-${builtAt.replace(/[-:]/g, '').replace(/\.\d+Z$/, 'Z')}`
const payload = {
  build_id: buildId,
  git_sha: sha,
  built_at: builtAt,
}
fs.writeFileSync(path.join(distDir, 'build-id.json'), `${JSON.stringify(payload, null, 2)}\n`)
console.log(`wrote frontend/dist/build-id.json ${buildId}`)
