import { useInfiniteQuery, useQuery } from '@tanstack/react-query'
import { Link, useParams } from 'react-router'
import { API_BASE_URL, filingsFeedUrl, isNotFound } from '../api/client'
import {
  callSummariesQuery,
  callsQuery,
  companyQuery,
  filingsQuery,
} from '../api/queries'
import { PagedFilingList } from '../components/PagedFilingList'
import { ExternalLink } from '../components/ExternalLink'
import { FilingForecasts } from '../components/FilingForecasts'
import { InsiderActivity } from '../components/InsiderActivity'
import { ErrorMessage, Loading } from '../components/QueryStatus'
import { Section } from '../components/Section'
import { edgarCompanyUrl, formatDate, formatEasternTime } from '../lib/format'
import styles from './CompanyPage.module.css'
import { NotFoundPage } from './NotFoundPage'
import { usePageTitle } from '../lib/usePageTitle'

export function CompanyPage() {
  const { ticker = '' } = useParams()
  const company = useQuery(companyQuery(ticker))
  const filings = useInfiniteQuery({
    ...filingsQuery({ cik: company.data?.cik }),
    enabled: company.data !== undefined,
  })
  usePageTitle(
    company.data
      ? `${company.data.name} (${company.data.ticker})`
      : isNotFound(company.error)
        ? 'Company not found'
        : ticker.toUpperCase(),
  )

  if (company.isPending) return <Loading />
  if (isNotFound(company.error)) return <NotFoundPage what="company" />
  if (company.isError) return <ErrorMessage error={company.error} />

  const { name, cik, exchange, industry } = company.data
  return (
    <>
      <header className={styles.header}>
        <div>
          <h1>{name}</h1>
          <p className={styles.facts}>
            <strong>{company.data.ticker}</strong>
            {exchange && <span>{exchange}</span>}
            {industry && <span>{industry}</span>}
            <span>CIK {cik}</span>
          </p>
        </div>
        <p className={styles.actions}>
          <Link
            to={`/alerts?ticker=${company.data.ticker}`}
            className="primary"
          >
            Get alerts for {company.data.ticker}
          </Link>
          <ExternalLink href={filingsFeedUrl({ cik })}>
            Atom feed{' '}
            <span className="visually-hidden">
              of {company.data.ticker} filings
            </span>
          </ExternalLink>
          <ExternalLink href={edgarCompanyUrl(cik)}>
            <span className="visually-hidden">All filings on </span>EDGAR
          </ExternalLink>
        </p>
      </header>
      <NextCall ticker={company.data.ticker} />
      <LatestCallQA ticker={company.data.ticker} />
      <InsiderActivity ticker={company.data.ticker} />
      <FilingForecasts ticker={company.data.ticker} />
      <Section title="Recent filings">
        {filings.data ? (
          <PagedFilingList
            pages={filings.data.pages}
            hasNextPage={filings.hasNextPage}
            isFetchingNextPage={filings.isFetchingNextPage}
            fetchNextPage={filings.fetchNextPage}
            error={filings.error}
            empty="No filings collected yet."
            showCompany={false}
          />
        ) : filings.isError ? (
          <ErrorMessage error={filings.error} />
        ) : (
          <Loading />
        )}
      </Section>
    </>
  )
}

/** The next investor call the company's 8-Ks announced, if any (the parser looks up to 120 days
 * ahead), with its calendar feed. Nothing while loading or when none is announced. */
function NextCall({ ticker }: { ticker: string }) {
  const calls = useQuery(callsQuery(120, ticker))
  const next = calls.data?.items[0]
  if (!next) return null
  const url = next.webcast_url
  const feed = `${API_BASE_URL}/calls.ics?ticker=${encodeURIComponent(ticker)}`
  return (
    <Section title="Next call">
      <p>
        {next.kind},{' '}
        {next.starts_at ? (
          <time dateTime={next.starts_at}>
            {formatEasternTime(next.starts_at)}
          </time>
        ) : (
          <time dateTime={next.day}>{formatDate(next.day)}</time>
        )}
        {url && /^https?:\/\//.test(url) && (
          <>
            {' '}
            · <ExternalLink href={url}>Webcast</ExternalLink>
          </>
        )}{' '}
        · <Link to={`/filings/${next.accession_no}`}>Announcement</Link> ·{' '}
        <ExternalLink href={feed}>Calendar feed of {ticker} calls</ExternalLink>
      </p>
    </Section>
  )
}

/** The company's latest earnings call whose Q&A was summarized, if any (ADR-0022). */
function LatestCallQA({ ticker }: { ticker: string }) {
  const calls = useQuery(callSummariesQuery(1, ticker))
  const latest = calls.data?.items[0]
  if (!latest) return null
  return (
    <Section
      title="Latest earnings call Q&A"
      aside={
        <time dateTime={latest.call_date} className="muted">
          {formatDate(latest.call_date)}
        </time>
      }
    >
      <p>
        <Link to={`/calls/qa/${latest.id}`}>
          <strong>{latest.headline}</strong>
        </Link>
      </p>
      <p>{latest.summary}</p>
      <p className="muted">
        An automated summary of {latest.exchanges.length} analysts' questions,
        from {ticker}'s own transcript.
      </p>
    </Section>
  )
}
