import { YearToDate } from '../api'
import { ytdRows } from '../ytd'

// The "Year to date" summary of the household: each active member with the
// XP of this year, most XP first. The kiosk screen and the manager page both
// show it. `className` gives the section the style of its screen, and
// `mySlug` marks the row of the member of a kiosk screen.
export default function YearToDateSection({ summary, className, mySlug }: {
  summary: YearToDate | null
  className: string
  mySlug?: string
}) {
  const rows = ytdRows(summary, mySlug)
  if (!summary || rows.length === 0) return null

  return (
    <section className={`j-stack ${className}`} aria-label="Year to date">
      <h2 className="j-label">Year to date · {summary.year}</h2>
      <ul className="j-list">
        {rows.map(row => (
          <li key={row.slug} className={`j-list-row ytd-row ${row.me ? 'me' : ''}`}>
            <span className="j-list-main ytd-name">{row.name}</span>
            <span className="ytd-xp j-num">{row.earned} XP</span>
          </li>
        ))}
      </ul>
    </section>
  )
}
