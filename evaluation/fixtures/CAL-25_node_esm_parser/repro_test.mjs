import test from "node:test";
import assert from "node:assert/strict";
import { parseTags } from "./src/tags.mjs";

test("returns empty array when raw is null or undefined", () => {
  assert.deepEqual(parseTags(undefined), []);
  assert.deepEqual(parseTags(null), []);
});
