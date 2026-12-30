// Unit tests for the rows of the "Year to date" section of the manager page.
// The page shows the summary of the household without a member of its own,
// so no row is marked. The pure helper is the same one that the kiosk uses.
// They run on node's own test runner: `npm test` in this directory.

import assert from "node:assert/strict";
import test from "node:test";

import type { YearToDate } from "./api.ts";
import { ytdRows } from "./ytd.ts";

const summary: YearToDate = {
  year: 2026,
  members: [
    { slug: "alpha", name: "Alpha", earned: 12 },
    { slug: "beta", name: "Beta", earned: 80 },
  ],
};

test("the manager page lists every member, most XP first", () => {
  assert.deepEqual(
    ytdRows(summary).map(row => [row.name, row.earned]),
    [["Beta", 80], ["Alpha", 12]],
  );
});

test("the manager page marks no row", () => {
  assert.deepEqual(ytdRows(summary).filter(row => row.me), []);
});

test("the manager page hides the section before the summary arrives", () => {
  assert.equal(ytdRows(null).length, 0);
});
