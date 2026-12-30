import { YearToDate } from '../api'
import { ytdEarned, ytdRows } from '../ytd'

// The "Year to date" summary. Without `slug`, the section is the list of the
// active members with the XP of this year, most XP first, for the manager
// page. With `slug`, it is the single value of that member, for the kiosk
// screen of the member. `className` gives the section the style of its
// screen.
export default function YearToDateSection({ summary, className, slug }: {
  summary: YearToDate | null
  className: string
  slug?: string
}) {
  if (!summary) return null

  if (slug) {
    return (
      <section className={`j-stack ${className}`} aria-label="Year to date">
        <h2 className="j-label">Year to date · {summary.year}</h2>
        <div className="ytd-mine j-num">{ytdEarned(summary, slug)} XP</div>
      </section>
    )
  }

  const rows = ytdRows(summary)
  if (rows.length === 0) return null

  return (
    <section className={`j-stack ${className}`} aria-label="Year to date">
      <h2 className="j-label">Year to date · {summary.year}</h2>
      <ul className="j-list">
        {rows.map(row => (
          <li key={row.slug} className="j-list-row ytd-row">
            <span className="j-list-main ytd-name">{row.name}</span>
            <span className="ytd-xp j-num">{row.earned} XP</span>
          </li>
        ))}
      </ul>
    </section>
  )
}
