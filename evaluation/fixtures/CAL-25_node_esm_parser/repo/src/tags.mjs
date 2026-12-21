export function parseTags(raw) {
  // Should return [] for null/undefined/empty inputs
  return raw.split(",").map((s) => s.trim()).filter(Boolean);
}
