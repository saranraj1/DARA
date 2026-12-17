import test from 'node:test';
import assert from 'node:assert/strict';
import { slugify } from './src/slug.mjs';

test('handles null/undefined slugify cleanly', () => {
  assert.equal(slugify(null), '');
  assert.equal(slugify(undefined), '');
});
