// Diagnostic only. Replay the unedited peer C draft when its CLI cannot
// record a signed result. Preserve the official record failure in the report.
import assert from 'node:assert/strict'
import { readFileSync, mkdirSync } from 'node:fs'
import { resolve } from 'node:path'
import { pathToFileURL } from 'node:url'

const [, , peer, directory] = process.argv
const load = file => import(pathToFileURL(resolve(peer, 'cli', file)))
const { cDriver } = await load('c/driver.mjs')
const { compilePort, replay } = await load('native.mjs')
const read = file => readFileSync(resolve(directory, file), 'utf8')
const shape = JSON.parse(read('bridge.json'))
const rows = JSON.parse(read('cases.json'))
const source = resolve(directory, shape.source)
assert.equal(shape.language, 'c')
assert.deepEqual(shape.types, ['i64', 'i64'])
assert.equal(shape.result, 'i64')
assert.equal(shape.c, undefined)
// Only the fixed, signed C11 two-argument fixture has this declaration.
assert.ok(readFileSync(source, 'utf8').startsWith('int balance(int n, int offset) {'))
assert.equal(shape.function, 'balance')

const observer = resolve('observer')
mkdirSync(observer)
const observe = contract => cDriver(source, shape.function, contract, observer)(rows)
const raw = observe(shape)
const declared = observe({ ...shape, c: { parameters: ['int', 'int'], output: 'int' } })
const built = resolve('program')
mkdirSync(built)
const { path } = compilePort(built, { ...shape, code: read('port.blood'), tests: null })
const actual = replay(path, rows, shape.result)
console.log(JSON.stringify({ raw, declared, actual }))
