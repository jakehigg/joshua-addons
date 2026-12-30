// Unit tests for the value of the "Year to date" section of a kiosk screen:
// the XP of the member of the screen, and nothing of another member.
// They run on node's own test runner, with node's type stripping, so the web
// UI needs no test package: `npm test` in this directory.

import assert from "node:assert/strict";
import test from "node:test";

import type { YearToDate } from "./api.ts";
import { ytdEarned } from "./ytd.ts";

const summary: YearToDate = {
  year: 2026,
  members: [
    { slug: "beta", name: "Beta", earned: 45 },
    { slug: "gamma", name: "Gamma", earned: 25 },
    { slug: "alpha", name: "Alpha", earned: 0 },
  ],
};

test("the screen of a member shows the XP of that member", () => {
  assert.equal(ytdEarned(summary, "gamma"), 25);
});

test("the screen of a member shows no figure of another member", () => {
  // The screen gets one number, and it is the number of its own member.
  for (const other of summary.members.filter(m => m.slug !== "gamma")) {
    assert.notEqual(ytdEarned(summary, "gamma"), other.earned);
  }
});

test("the value holds no name, so no other name can reach the screen", () => {
  assert.equal(typeof ytdEarned(summary, "gamma"), "number");
});

test("a member with 0 XP this year shows 0", () => {
  assert.equal(ytdEarned(summary, "alpha"), 0);
});

test("a member with no entry in the summary shows 0", () => {
  assert.equal(ytdEarned(summary, "delta"), 0);
});

test("no summary gives 0", () => {
  assert.equal(ytdEarned(null, "gamma"), 0);
});
