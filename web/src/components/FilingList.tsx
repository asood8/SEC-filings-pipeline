import { Link } from 'react-router'
import type { Filing, SearchResult } from '../api/client'
import {
  formatDate,
  formatDayAndMonth,
  formatWeekdayName,
  formLabel,
} from '../lib/format'
import { Section } from './Section'
import { FollowsLine } from './WhatFollows'
import styles from './FilingList.module.css'

/** Search results also carry a snippet of their summary, shown under the headline. */
type Item = Filing & Partial<Pick<SearchResult, 'snippet'>>

type Props = {
  filings: Item[]
  /** Hide the company on a company's own page. */
  showCompany?: boolean
  /** Under a heading for each day, for a list in date order. */
  byDay?: boolean
}

export function FilingList({
  filings,
  showCompany = true,
  byDay = false,
}: Props) {
  if (!byDay)
    return (
      <ul className={`${styles.list} ${showCompany ? '' : styles.dated}`}>
        {filings.map((filing) => (
          <FilingItem
            key={filing.accession_no}
            filing={filing}
            showCompany={showCompany}
            showDate
          />
        ))}
      </ul>
    )
  return days(filings).map(([day, ofDay]) => (
    <Section
      key={day}
      title={<time dateTime={day}>{formatDayAndMonth(day)}</time>}
      aside={<span className="muted">{formatWeekdayName(day)}</span>}
    >
      <ul className={styles.list}>
        {ofDay.map((filing) => (
          <FilingItem
            key={filing.accession_no}
            filing={filing}
            showCompany={showCompany}
          />
        ))}
      </ul>
    </Section>
  ))
}

/** The filings of each day, in the order given. */
function days(filings: Item[]): [string, Item[]][] {
  const byDay = new Map<string, Item[]>()
  for (const filing of filings)
    byDay.set(filing.filed_at, [...(byDay.get(filing.filed_at) ?? []), filing])
  return [...byDay]
}

function FilingItem({
  filing,
  showCompany,
  showDate = false,
}: {
  filing: Item
  showCompany: boolean
  showDate?: boolean
}) {
  const unusual = filing.timeline_score?.unusual
  const strong = unusual || !filing.form_type.startsWith('4')
  const date = (
    <time dateTime={filing.filed_at}>{formatDate(filing.filed_at)}</time>
  )
  return (
    <li className={styles.item}>
      <span className={styles.lead}>
        {showCompany ? (
          <Link to={`/companies/${filing.ticker}`} className={styles.ticker}>
            {filing.ticker}
          </Link>
        ) : (
          <span className={styles.when}>{date}</span>
        )}
      </span>
      <div className={styles.main}>
        <Link
          to={`/filings/${filing.accession_no}`}
          className={`${styles.headline} ${strong ? styles.strong : ''}`}
          data-headline
        >
          {filing.headline ?? (
            <span className={styles.pending}>
              {formLabel(filing.form_type)} filing, summary pending
            </span>
          )}
        </Link>
        {showCompany && (
          <div className={styles.company}>{filing.company_name}</div>
        )}
        {filing.snippet && filing.snippet.length > 0 && (
          <p className={styles.snippet}>
            {filing.snippet.map((part, i) =>
              part.match ? <mark key={i}>{part.text}</mark> : part.text,
            )}
          </p>
        )}
        <FollowsLine follows={filing.timeline_score?.follows} />
      </div>
      <span className={styles.end}>
        {unusual && <span className="badge unusual">Unusual</span>}
        <span className="badge">{formLabel(filing.form_type)}</span>
        {showDate && showCompany && date}
      </span>
    </li>
  )
}
