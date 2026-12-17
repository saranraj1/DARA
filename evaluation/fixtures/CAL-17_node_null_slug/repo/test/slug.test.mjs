import test from 'node:test';
import assert from 'node:assert/strict';
import { slugify } from '../src/slug.mjs';

test('slugifies normal text', () => {
  assert.equal(slugify('Hello World'), 'hello-world');
});
