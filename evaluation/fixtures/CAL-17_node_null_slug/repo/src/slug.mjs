export function slugify(input) {
  return input.trim().toLowerCase().replace(/\s+/g, '-');
}
