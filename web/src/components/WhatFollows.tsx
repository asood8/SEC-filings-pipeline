import { Link } from 'react-router'
import type { Follows } from '../api/client'
import { DirectionArrow } from './DirectionArrow'
import { DataTable } from './DataTable'
import tableStyles from './DataTable.module.css'
import { Section } from './Section'
import { barScale } from '../lib/barScale'
import { ShareBar } from './ShareBar'
import styles from './WhatFollows.module.css'

const count = new Intl.NumberFormat('en-US')

/** An unusual filing's direction: which later filings came after others like it, at large
 * companies, more or less often than usual (ADR-0024). Counts of past filings, worded as such:
 * never what this company will do. */
export function WhatFollows({
  follows,
  ticker,
}: {
  follows: Follows | null
  ticker: string
}) {
  return (
    <Section
      id="what-follows"
      title="What comes after filings like this"
      aside={<Link to="/about#what-follows">How this is counted</Link>}
    >
      {follows ? (
        <Counted follows={follows} ticker={ticker} />
      ) : (
        <p>
          Filings like this one are too few, or too different from each other,
          to say.
        </p>
      )}
    </Section>
  )
}

function Counted({ follows, ticker }: { follows: Follows; ticker: string }) {
  const days = follows.horizon_days
  const years = yearsOf(follows)
  if (follows.kinds.length === 0)
    return (
      <>
        <p>
          Nothing in particular: no kind of later filing counted here came
          clearly more or less often than usual within {days} days.
        </p>
        <p className="muted">
          From {count.format(follows.cases)} {follows.filings} by large US
          companies, {years}.
        </p>
      </>
    )
  const scale = barScale(
    follows.kinds.flatMap((kind) => [kind.share, kind.usual]),
  )
  return (
    <>
      <p>
        At large US companies, {follows.filings} were followed within {days}{' '}
        days by these filings more (▲) or less (▼) often than usual. The line on
        each bar is the usual share.
      </p>
      <DataTable
        caption={`Filings that came within ${days} days after ${follows.filings}, and how often they usually come`}
      >
        <thead role="rowgroup">
          <tr role="row">
            <th scope="col" role="columnheader">
              Followed by
            </th>
            <th scope="col" role="columnheader" className={tableStyles.number}>
              After these
            </th>
            <th scope="col" role="columnheader" className={tableStyles.number}>
              Usually
            </th>
          </tr>
        </thead>
        <tbody role="rowgroup">
          {follows.kinds.map((kind) => (
            <tr role="row" key={kind.filing}>
              <th scope="row" role="rowheader">
                {kind.filing.charAt(0).toUpperCase() + kind.filing.slice(1)}
              </th>
              <td
                role="cell"
                className={tableStyles.number}
                data-label="After these"
              >
                <ShareBar
                  share={kind.share}
                  usual={kind.usual}
                  scale={scale}
                  title={`After these: ${kind.share_text}. Usually: ${kind.usual_text}.`}
                >
                  <DirectionArrow
                    up={kind.direction === 'more'}
                    label={`${kind.direction} often than usual`}
                  />{' '}
                  {kind.share_text}
                </ShareBar>
              </td>
              <td
                role="cell"
                className={tableStyles.number}
                data-label="Usually"
              >
                {kind.usual_text}
              </td>
            </tr>
          ))}
        </tbody>
      </DataTable>
      <p className={tableStyles.note}>
        From {count.format(follows.cases)} such filings, {years}, each its
        company&apos;s first in at least a year. These count past filings by
        many companies. They aren&apos;t a forecast for {ticker}, and
        aren&apos;t investment advice.
      </p>
    </>
  )
}

/** The same in a line, for lists: the likeliest filing that came more often than usual, when the
 * API marks it (in at least 10% of cases). The home page can keep to the filings with one. */
export function FollowsLine({ follows }: { follows?: Follows | null }) {
  if (!follows?.marked) return null
  const [top] = follows.kinds
  return (
    <p className={styles.line}>
      <DirectionArrow up /> More often followed by {top.filing}:{' '}
      {top.share_text} of cases, {top.usual_text} usually
    </p>
  )
}

/** "2006 to 2023": `until` is the day after the last one counted. */
function yearsOf({ since, until }: Follows): string {
  const last = new Date(`${until}T00:00:00Z`)
  last.setUTCDate(last.getUTCDate() - 1)
  return `${since.slice(0, 4)} to ${last.getUTCFullYear()}`
}
