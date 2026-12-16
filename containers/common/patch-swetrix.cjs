const assert = require('node:assert/strict')
const { cpSync, existsSync, mkdirSync, readFileSync, rmSync } = require('node:fs')
const { createRequire } = require('node:module')
const { dirname, join } = require('node:path')
const semver = require('/patches/semver')

const app = '/app/node_modules'
const locked = '/patches/node_modules'
const patches = JSON.parse(readFileSync('/patches/package.json')).dependencies
const manifest = (directory) => JSON.parse(readFileSync(join(directory, 'package.json')))
const version = (directory) => manifest(directory).version

function installedDependency(directory, name) {
  const local = createRequire(join(directory, 'package.json'))
  return local.resolve.paths(name)?.map(folder => join(folder, name))
    .find(folder => existsSync(join(folder, 'package.json')))
}

const installed = []
for (const name of Object.keys(patches)) {
  const target = join(app, name)
  const replacement = join(locked, name)
  if (!existsSync(join(target, 'package.json')) || semver.gte(version(target), version(replacement))) continue
  rmSync(target, { recursive: true })
  cpSync(replacement, target, { recursive: true })
  installed.push([target, replacement])
}

// Resolve changed runtime requirements locally to the patched package. Keep
// unrelated packages on the dependency versions selected by Swetrix.
function patchDependencies(target, replacement) {
  const pkg = manifest(target)
  for (const [name, range] of Object.entries(pkg.dependencies ?? {})) {
    const current = installedDependency(target, name)
    if (current && semver.satisfies(version(current), range)) continue
    const dependency = installedDependency(replacement, name)
    assert(dependency && semver.satisfies(version(dependency), range), `${pkg.name} requires ${name}@${range}`)
    const nested = join(target, 'node_modules', name)
    mkdirSync(dirname(nested), { recursive: true })
    cpSync(dependency, nested, { recursive: true })
    patchDependencies(nested, dependency)
  }
}

for (const [target, replacement] of installed) {
  patchDependencies(target, replacement)
  const pkg = manifest(target)
  for (const [name, range] of Object.entries(pkg.peerDependencies ?? {})) {
    if (pkg.peerDependenciesMeta?.[name]?.optional) continue
    const current = installedDependency(target, name)
    assert(current && semver.satisfies(version(current), range), `${pkg.name} requires ${name}@${range}`)
  }
}
