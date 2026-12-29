import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";

const css = readFileSync(new URL("../src/styles.css", import.meta.url), "utf8");
const tokens = new Map(
  [...css.matchAll(/--ink-([\w-]+):\s*#([0-9a-f]{6});/gi)].map(
    ([, key, hex]) => [key, hex],
  ),
);

// Relative luminance per WCAG 2.2, using the unrounded contrast ratio.
function luminance(hex) {
  const [r, g, b] = hex.match(/../g).map((part) => {
    const channel = parseInt(part, 16) / 255;
    return channel <= 0.04045
      ? channel / 12.92
      : ((channel + 0.055) / 1.055) ** 2.4;
  });
  return 0.2126 * r + 0.7152 * g + 0.0722 * b;
}

test("small dashboard labels stay legible on white and tinted panels", () => {
  const surfaces = {
    muted: ["f7f8fb", "fcfcfe"],
    secondary: ["faf8ff", "f8f6fc"],
    accent: ["f0ecff", "f1edfd"],
    ok: ["eaf6f0", "eff9f4"],
    warning: ["fcf3e5", "fff1d7", "fff4e9"],
    error: ["fcebed", "fff4f4"],
  };
  for (const [name, backgrounds] of Object.entries(surfaces)) {
    assert.ok(tokens.has(name), `Missing --ink-${name}`);
    const fg = luminance(tokens.get(name));
    for (const hex of ["ffffff", ...backgrounds]) {
      const ratio = (luminance(hex) + 0.05) / (fg + 0.05);
      assert.ok(ratio >= 4.5, `--ink-${name} on #${hex} has contrast ${ratio}`);
    }
  }
});
