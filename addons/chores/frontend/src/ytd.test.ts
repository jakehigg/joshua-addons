// Unit tests for the rows of the "Year to date" summary: the order, a member
// with no XP, and the mark of the member of the screen.
// They run on node's own test runner, with node's type stripping, so the web
// UI needs no test package: `npm test` in this directory.

import assert from "node:assert/strict";
import test from "node:test";

import type { YearToDate } from "./api.ts";
import { ytdRows } from "./ytd.ts";

const summary: YearToDate = {
  year: 2026,
  members: [
    { slug: "beta", name: "Beta", earned: 45 },
    { slug: "gamma", name: "Gamma", earned: 25 },
    { slug: "alpha", name: "Alpha", earned: 0 },
  ],
};

test("the rows come with the most XP first", () => {
  const rows = ytdRows({ year: 2026, members: [...summary.members].reverse() });
  assert.deepEqual(
    rows.map(row => [row.name, row.earned]),
    [["Beta", 45], ["Gamma", 25], ["Alpha", 0]],
  );
});

test("a member with no XP this year shows 0", () => {
  const rows = ytdRows(summary);
  assert.equal(rows[rows.length - 1].name, "Alpha");
  assert.equal(rows[rows.length - 1].earned, 0);
});

test("two members with the same XP keep the order of the server", () => {
  const tie: YearToDate = {
    year: 2026,
    members: [
      { slug: "beta", name: "Beta", earned: 10 },
      { slug: "alpha", name: "Alpha", earned: 10 },
    ],
  };
  assert.deepEqual(ytdRows(tie).map(row => row.slug), ["beta", "alpha"]);
});

test("the member of the screen is marked", () => {
  const rows = ytdRows(summary, "gamma");
  assert.deepEqual(rows.filter(row => row.me).map(row => row.slug), ["gamma"]);
});

test("no summary gives no rows", () => {
  assert.deepEqual(ytdRows(null, "alpha"), []);
});
