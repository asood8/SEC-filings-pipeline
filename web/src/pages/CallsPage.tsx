import { useQuery } from '@tanstack/react-query'
import { Link } from 'react-router'
import { API_BASE_URL, type UpcomingCall } from '../api/client'
import { callSummariesQuery, callsQuery } from '../api/queries'
import { ExternalLink } from '../components/ExternalLink'
import { ErrorMessage, Loading } from '../components/QueryStatus'
import { Section } from '../components/Section'
import {
  formatDate,
  formatDayAndMonth,
  formatEasternClock,
  formatWeekdayName,
} from '../lib/format'
import { usePageTitle } from '../lib/usePageTitle'
import styles from './CallsPage.module.css'

const DAYS = 60

/** The calls in day order, grouped by day. */
function byDay(calls: UpcomingCall[]): [string, UpcomingCall[]][] {
  const days = new Map<string, UpcomingCall[]>()
  for (const call of calls)
    days.set(call.day, [...(days.get(call.day) ?? []), call])
  return [...days]
}

/** Earnings calls and other investor events the watchlist's 8-Ks announce, with a calendar feed
 * to subscribe to. */
export function CallsPage() {
  usePageTitle('Upcoming calls')
  const query = useQuery(callsQuery(DAYS))
  const feed = `${API_BASE_URL}/calls.ics`

  return (
    <>
      <h1>Upcoming calls</h1>
      <p className="lede">
        Earnings calls, Q&amp;A sessions, and investor days that watchlist
        companies announced in their 8-Ks, for the next {DAYS} days. Times are
        US Eastern. The calls themselves are on the companies' websites.
      </p>
      <p className={styles.feed}>
        <ExternalLink href={feed}>Calendar feed</ExternalLink> Subscribe once
        and every announced call appears in your calendar: in Google Calendar,
        Other calendars, From URL, and paste {feed}
      </p>
      {query.isPending ? (
        <Loading />
      ) : query.isError ? (
        <ErrorMessage error={query.error} />
      ) : query.data.items.length === 0 ? (
        <p className={styles.none}>
          No calls announced for the next {DAYS} days.
        </p>
      ) : (
        byDay(query.data.items).map(([day, calls]) => (
          <Section
            key={day}
            title={<time dateTime={day}>{formatDayAndMonth(day)}</time>}
            aside={<span className="muted">{formatWeekdayName(day)}</span>}
          >
            <ul className={styles.calls}>
              {calls.map((call) => (
                <Call key={`${call.ticker}-${call.day}`} call={call} />
              ))}
            </ul>
          </Section>
        ))
      )}
      <RecentQA />
    </>
  )
}

const RECENT = 10

/** The latest earnings calls whose Q&A was summarized, from the companies' own transcripts
 * (ADR-0022). Nothing while loading or before any call was summarized. */
function RecentQA() {
  const query = useQuery(callSummariesQuery(RECENT))
  if (query.isError) return <ErrorMessage error={query.error} />
  if (!query.data?.items.length) return null
  return (
    <Section
      title="Recent earnings call Q&A"
      aside={<span className="muted">Automated summaries</span>}
    >
      <p className="muted">
        What analysts asked and management answered, from the transcripts some
        companies publish on their own sites.
      </p>
      <ul className={styles.calls}>
        {query.data.items.map((call) => (
          <li key={call.id} className={styles.recent}>
            <Link to={`/companies/${call.ticker}`} className={styles.ticker}>
              {call.ticker}
            </Link>
            <Link to={`/calls/qa/${call.id}`} className={styles.headline}>
              {call.headline}
            </Link>
            <time dateTime={call.call_date} className={styles.date}>
              {formatDate(call.call_date)}
            </time>
          </li>
        ))}
      </ul>
    </Section>
  )
}

function Call({ call }: { call: UpcomingCall }) {
  return (
    <li className={styles.call}>
      <span className={styles.time}>
        {call.starts_at ? (
          <time dateTime={call.starts_at}>
            {formatEasternClock(call.starts_at)}
          </time>
        ) : (
          <span className="muted">Time not given</span>
        )}
      </span>
      <Link to={`/companies/${call.ticker}`} className={styles.ticker}>
        {call.ticker}
      </Link>
      <span className={styles.what}>
        {call.company_name}: {call.kind}
      </span>
      <span className={styles.links}>
        {call.webcast_url && /^https?:\/\//.test(call.webcast_url) && (
          <ExternalLink href={call.webcast_url}>Webcast</ExternalLink>
        )}
        <Link to={`/filings/${call.accession_no}`}>Filing</Link>
      </span>
    </li>
  )
}
