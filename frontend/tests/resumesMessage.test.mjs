// Run with: npm test
import assert from 'node:assert/strict';
import test from 'node:test';
import { resumesMessage } from '../lib/resumesMessage.mjs';

const message = (state) => resumesMessage({ count: 0, loading: false, error: null, backend: 'online', ...state });

test('an empty history is only claimed after a successful load', () => {
  assert.match(message({}), /^Nothing yet/);
  for (const state of [{ error: 'Boom' }, { backend: 'checking' }, { backend: 'waking' }, { backend: 'offline' }, { loading: true }]) {
    assert.doesNotMatch(message(state), /Nothing yet/, JSON.stringify(state));
  }
  assert.equal(message({ error: 'Boom' }), 'Boom');
});

test('a failed refresh is reported above an existing list', () => {
  assert.equal(message({ count: 3, error: 'Boom' }), 'This list may be out of date. Boom');
});

test('a loaded list needs no message', () => {
  assert.equal(message({ count: 3 }), null);
  assert.equal(message({ count: 3, loading: true }), null);
});
