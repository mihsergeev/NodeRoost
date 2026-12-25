import assert from 'node:assert/strict'
import { test } from 'node:test'
import { canonCidr, cidrsOverlap } from '../src/cidr.ts'

test('IPv4 routes are compared with host bits cleared', () => {
  assert.equal(canonCidr('10.0.0.1/24'), '10.0.0.0/24')
  assert.equal(canonCidr('10.0.0.0/24'), '10.0.0.0/24')
  assert.equal(canonCidr(' 203.0.113.7 '), '203.0.113.7/32')
  assert.equal(canonCidr('192.168.77.130/25'), '192.168.77.128/25')
  assert.equal(canonCidr('8.8.8.8/0'), '0.0.0.0/0')
})

test('IPv6 routes are lowercased and get a host prefix', () => {
  assert.equal(canonCidr('2001:DB8::1'), '2001:db8::1/128')
  assert.equal(canonCidr('2001:DB8::/32'), '2001:db8::/32')
})

test('anything that is not an address is left for the backend to reject', () => {
  assert.equal(canonCidr('300.1.1.1/24'), '300.1.1.1/24')
  assert.equal(canonCidr('10.0.0.0/40'), '10.0.0.0/40')
  assert.equal(canonCidr('example.com'), 'example.com')
})

test('a wide network overlaps the narrower one it contains, in both directions', () => {
  assert.equal(cidrsOverlap('10.0.0.0/8', '10.5.0.0/16'), true)
  assert.equal(cidrsOverlap('10.5.7.9', '10.5.0.0/16'), true)
  assert.equal(cidrsOverlap('0.0.0.0/0', '192.168.1.0/24'), true)
  assert.equal(cidrsOverlap('10.6.0.0/16', '10.5.0.0/16'), false)
  assert.equal(cidrsOverlap('example.com', '10.5.0.0/16'), false)
})
