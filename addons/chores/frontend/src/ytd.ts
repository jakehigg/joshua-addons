// The figures of the "Year to date" summary. The logic is here, apart from
// the screen, so that `npm test` can check it.

import type { YearToDate, YearToDateMember } from './api'

// The members with the most XP first, for the list of the manager page. The
// server sorts them, and this sort keeps that order for two members with the
// same XP. A member with 0 XP stays in the list, at the end.
export function ytdRows(summary: YearToDate | null): YearToDateMember[] {
  if (!summary) return []
  return [...summary.members].sort((a, b) => b.earned - a.earned)
}

// The XP that one member earned this year, for a kiosk screen. A member
// with no entry in the summary earned 0.
export function ytdEarned(summary: YearToDate | null, slug: string): number {
  if (!summary) return 0
  return summary.members.find(member => member.slug === slug)?.earned ?? 0
}
