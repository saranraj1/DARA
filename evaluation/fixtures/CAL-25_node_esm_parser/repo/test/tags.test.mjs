import test from "node:test";
import assert from "node:assert/strict";
import { parseTags } from "../src/tags.mjs";

test("parses comma separated tags", () => {
  assert.deepEqual(parseTags("ai, ml"), ["ai", "ml"]);
});
