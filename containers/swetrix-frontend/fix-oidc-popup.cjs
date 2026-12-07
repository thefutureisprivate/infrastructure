const assert = require('node:assert/strict')
const { createHash } = require('node:crypto')
const { copyFileSync, readFileSync, readdirSync, writeFileSync } = require('node:fs')
const { join } = require('node:path')

const build = '/app/build'
const assets = join(build, 'client/assets')
const original = 'login-CzYGfTro.js'
const originalAuth = 'useAuthProxy-CYwyP-6z.js'
const originalManifest = 'manifest-7b3347f2.js'
const sha256 = (text) => createHash('sha256').update(text).digest('hex')

const script = readFileSync(join(assets, original), 'utf8')
const auth = readFileSync(join(assets, originalAuth), 'utf8')
assert.equal(sha256(script), '20afcf448f3f52837c4ae58fc7974ce87806c9a7ef7f809908a4ae478d561592')
assert.equal(sha256(auth), '6e052a4733463d6a14ae029c643334aba505e983db7055e48e45bd760e0fd89c')
// Cross-origin opener isolation can report a closed popup before Kanidm returns.
const updated = script
  .replace('for(t.location.href=o,setTimeout(t.close,a);;)',
    't.location.href=o;const oidcPoll=new AbortController,oidcTimer=setTimeout(()=>{oidcPoll.abort();k(!1);t.close()},a);try{while(!oidcPoll.signal.aborted)')
  .replace('await ae(ge);try{let i=await Ce(n,e,!E);',
    'await ae(ge);if(oidcPoll.signal.aborted)return;try{let i=await Ce(n,e,!E,oidcPoll.signal);if(oidcPoll.signal.aborted)return;')
  .replace('if(t.closed){k(!1);return}}}catch(e){g.error(typeof',
    'if(e!==`openid-connect`&&t.closed){k(!1);return}}}finally{clearTimeout(oidcTimer)}}catch(e){g.error(typeof')
const updatedAuth = auth
  .replace('async(e,t,n=!1)=>{let r=await(await fetch', 'async(e,t,n=!1,o)=>{let r=await(await fetch')
  .replace('provider:t,remember:n})}', 'provider:t,remember:n}),signal:o}')
assert.equal(sha256(updated), 'c1ff5bbfeec8fc68887deb4f15cdc04a44584d29d458283299cc79dfb66ba67f')
assert.equal(sha256(updatedAuth), '31f3262e426195c0a5929cfb7ecef496e66cfb6760d13d18d8599a0a23faf5bb')

const patchId = sha256(updated + updatedAuth).slice(0, 8)
const patched = `login-${patchId}.js`
const patchedAuth = `useAuthProxy-${patchId}.js`
const patchedManifest = `manifest-${patchId}.js`
writeFileSync(join(assets, patched), updated)
writeFileSync(join(assets, patchedAuth), updatedAuth)
copyFileSync(join(assets, originalManifest), join(assets, patchedManifest))
// Cached importers can still request the original immutable URLs.
const originals = new Set([original, originalAuth, originalManifest].map(file => join(assets, file)))
let loginReferences = 0
let authReferences = 0
let manifestReferences = 0
for (const file of readdirSync(build, { recursive: true })) {
  if (!/\.(?:js|mjs|json)$/.test(file)) continue
  const path = join(build, file)
  if (originals.has(path)) continue
  const before = readFileSync(path, 'utf8')
  if (before.includes(original)) loginReferences++
  if (before.includes(originalAuth)) authReferences++
  if (before.includes(originalManifest)) manifestReferences++
  const after = before.replaceAll(original, patched).replaceAll(originalAuth, patchedAuth)
    .replaceAll(originalManifest, patchedManifest)
  if (after !== before) writeFileSync(path, after)
}
assert(loginReferences > 0 && authReferences > 0 && manifestReferences > 0, 'Expected built login, auth and manifest references')
