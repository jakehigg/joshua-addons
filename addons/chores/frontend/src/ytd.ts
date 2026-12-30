// The rows of the "Year to date" summary. The logic is here, apart from the
// screen, so that `npm test` can check it.

import type { YearToDate, YearToDateMember } from './api'

export interface YtdRow extends YearToDateMember {
  // True for the member of the screen that shows the summary.
  me: boolean
}

// The members with the most XP first. The server sorts them, and this sort
// keeps that order for two members with the same XP. A member with 0 XP
// stays in the list, at the end. `mySlug` marks one row.
export function ytdRows(summary: YearToDate | null, mySlug?: string): YtdRow[] {
  if (!summary) return []
  return [...summary.members]
    .sort((a, b) => b.earned - a.earned)
    .map(member => ({ ...member, me: member.slug === mySlug }))
}
