import { useQuery } from '@tanstack/react-query'
import { Link, useParams } from 'react-router'
import { isNotFound, type FilingDetail } from '../api/client'
import { filingQuery } from '../api/queries'
import { ExternalLink } from '../components/ExternalLink'
import { FilingList } from '../components/FilingList'
import { Form4Transactions } from '../components/Form4Transactions'
import { OwnerNames } from '../components/OwnerNames'
import { ErrorMessage, Loading } from '../components/QueryStatus'
import { Section } from '../components/Section'
import { WhatFollows } from '../components/WhatFollows'
import {
  formatDate,
  formatDateTime,
  formatEasternTime,
  formLabel,
  isAmendment,
} from '../lib/format'
import { ITEMS_8K, TRANSACTION_CODES } from '../lib/glossary'
import { NotFoundPage } from './NotFoundPage'
import styles from './FilingPage.module.css'
import { usePageTitle } from '../lib/usePageTitle'

export function FilingPage() {
  const { accessionNo = '' } = useParams()
  const query = useQuery(filingQuery(accessionNo))
  usePageTitle(
    query.data
      ? filingTitle(query.data)
      : isNotFound(query.error)
        ? 'Filing not found'
        : undefined,
  )

  if (query.isPending) return <Loading />
  if (isNotFound(query.error)) return <NotFoundPage what="filing" />
  if (query.isError) return <ErrorMessage error={query.error} />

  const filing = query.data
  const title = filingTitle(filing)
  return (
    <article>
      <p className={styles.meta}>
        <Link to={`/companies/${filing.ticker}`} className={styles.ticker}>
          {filing.ticker}
        </Link>
        <span>{filing.company_name}</span>
        <span className="badge">{formLabel(filing.form_type)}</span>
        {filing.timeline_score?.unusual && (
          <span className="badge unusual">Unusual</span>
        )}
        <span>
          Filed{' '}
          <time dateTime={filing.filed_at}>{formatDate(filing.filed_at)}</time>
        </span>
      </p>
      <h1>{title}</h1>
      <p className={styles.original}>
        <ExternalLink href={filing.sec_url}>
          Read the original on sec.gov
        </ExternalLink>
      </p>

      <Amendments filing={filing} />
      <Summary filing={filing} />
      <HowUnusual filing={filing} />
      {filing.timeline_score?.unusual &&
        // Absent, not null, in a response cached before the API had it.
        filing.timeline_score.follows !== undefined && (
          <WhatFollows
            follows={filing.timeline_score.follows}
            ticker={filing.ticker}
          />
        )}
      {filing.investor_call && <InvestorCall call={filing.investor_call} />}
      {filing.form4 && <Form4Section filing={filing} form4={filing.form4} />}
      {filing.items && filing.items.length > 0 && (
        <Section title="Items reported">
          <ul className={styles.items}>
            {filing.items.map((item) => (
              <li key={item}>
                <strong>{item}</strong> {ITEMS_8K[item] ?? ''}
              </li>
            ))}
          </ul>
        </Section>
      )}
      {filing.exhibits.length > 0 && (
        <Section title="Exhibits">
          <ul>
            {filing.exhibits.map((exhibit) => (
              <li key={exhibit.filename}>
                <ExternalLink href={exhibit.sec_url}>
                  {exhibit.type}
                </ExternalLink>{' '}
                <span className="muted">{exhibit.filename}</span>
              </li>
            ))}
          </ul>
        </Section>
      )}
      {filing.nearby.length > 0 && (
        <Section
          title="Around the same time"
          aside={
            <span className="muted">
              {filing.ticker}&apos;s other filings within two weeks
            </span>
          }
        >
          <FilingList filings={filing.nearby} showCompany={false} />
        </Section>
      )}

      <Section title="Filing details">
        <dl className={styles.details}>
          <dt>Accession number</dt>
          <dd>{filing.accession_no}</dd>
          <dt>Filer CIK</dt>
          <dd>{filing.cik}</dd>
          {filing.accepted_at && (
            <>
              <dt>Accepted by the SEC</dt>
              <dd>{formatDateTime(filing.accepted_at)}</dd>
            </>
          )}
        </dl>
      </Section>
    </article>
  )
}

/** The headline, or "8-K filing" until the filing is summarized. */
function filingTitle(filing: FilingDetail): string {
  return filing.headline ?? `${formLabel(filing.form_type)} filing`
}

/**
 * How unusual the filing was for its company when it arrived, by the timeline model
 * (ADR-0024). Filings without a score (too little history to compare with) show nothing.
 */
function HowUnusual({ filing }: { filing: FilingDetail }) {
  const score = filing.timeline_score
  if (!score) return null
  return (
    <Section
      title="How unusual"
      aside={<Link to="/about#unusual-filings">How it works</Link>}
    >
      <p>
        {score.unusual && <strong>Unusual for {filing.ticker}. </strong>}
        {score.reason}
      </p>
      <p className="muted">
        From a model of each company&apos;s filing history. It describes the
        filing&apos;s type and timing, not whether its news is good or bad.
      </p>
    </Section>
  )
}

/** What an amendment amends, and what amended this filing (ADR-0021). */
function Amendments({ filing }: { filing: FilingDetail }) {
  const original = filing.amends
  const base = formLabel(filing.form_type.replace(/\/A$/, ''))
  const amended = filing.amended_by
  if (!isAmendment(filing.form_type) && amended.length === 0) return null
  return (
    <>
      {isAmendment(filing.form_type) && (
        <p className="notice">
          This is an amendment. It amends{' '}
          {original ? (
            <Link to={`/filings/${original.accession_no}`}>
              the {formLabel(original.form_type)} filed on{' '}
              {formatDate(filing.amends_filed_at ?? original.filed_at)}
            </Link>
          ) : filing.amends_filed_at ? (
            <>
              the {base} filed on {formatDate(filing.amends_filed_at)}, which
              isn&apos;t among the filings collected here
            </>
          ) : (
            <>an earlier {base}</>
          )}
          .
        </p>
      )}
      {amended.length > 0 && (
        <p className="notice">
          Amended later by{' '}
          {amended.map((amendment, i) => (
            <span key={amendment.accession_no}>
              {i > 0 && (i === amended.length - 1 ? ' and ' : ', ')}
              <Link to={`/filings/${amendment.accession_no}`}>
                the {formLabel(amendment.form_type)} filed on{' '}
                {formatDate(amendment.filed_at)}
              </Link>
            </span>
          ))}
          .
          {filing.form4 &&
            ' Lines an amendment restates are marked below; insider totals count its lines instead.'}
        </p>
      )}
    </>
  )
}

function InvestorCall({
  call,
}: {
  call: NonNullable<FilingDetail['investor_call']>
}) {
  const url = call.webcast_url
  return (
    <Section title={call.kind}>
      <p>
        {call.starts_at ? (
          <time dateTime={call.starts_at}>
            {formatEasternTime(call.starts_at)}
          </time>
        ) : (
          <time dateTime={call.day}>{formatDate(call.day)}</time>
        )}
        {url && /^https?:\/\//.test(url) && (
          <>
            {' · '}
            <ExternalLink href={url}>
              Webcast at {url.replace(/^https?:\/\//, '').replace(/\/$/, '')}
            </ExternalLink>
          </>
        )}
      </p>
      <p className="muted">
        As announced in the filing. The call itself, questions and answers
        included, is on the company's website, not in the filing.
      </p>
    </Section>
  )
}

function Summary({ filing }: { filing: FilingDetail }) {
  const summary = filing.summary
  if (!summary) {
    return (
      <p className="notice">
        This filing hasn't been summarized yet. The original is on sec.gov.
      </p>
    )
  }
  const unverified = summary.ungrounded_numbers ?? []
  const unknownNames = summary.ungrounded_names ?? []
  return (
    <Section title="Summary">
      <p className={styles.summary}>{summary.summary}</p>
      {summary.key_points.length > 0 && (
        <ul className={styles.points}>
          {summary.key_points.map((point) => (
            <li key={point}>{point}</li>
          ))}
        </ul>
      )}
      {unverified.length > 0 && (
        <p className="fine-print">
          Check these numbers against the original: {unverified.join(', ')}.
          They appear in the summary but weren't found in the filing's text.
        </p>
      )}
      {unknownNames.length > 0 && (
        <p className="fine-print">
          Check these names against the original: {unknownNames.join(', ')}. The
          summary uses them, but the filing's text doesn't.
        </p>
      )}
      <p className="muted">
        {summary.provider === 'template'
          ? "Written from the filing's structured data."
          : `Summarized by an AI model (${summary.model}), so it may contain errors.`}
      </p>
    </Section>
  )
}

type Form4 = NonNullable<FilingDetail['form4']>

function Form4Section({
  filing,
  form4,
}: {
  filing: FilingDetail
  form4: Form4
}) {
  const issuer = form4.issuer_ticker ? (
    <Link to={`/companies/${form4.issuer_ticker}`}>{form4.issuer_name}</Link>
  ) : (
    form4.issuer_name
  )
  return (
    <Section title="Insider trade">
      <dl className={styles.details}>
        <dt>Stock traded</dt>
        <dd>
          {issuer}
          {form4.issuer_cik !== filing.cik && (
            <span className="muted"> (filed by {filing.company_name})</span>
          )}
        </dd>
        <dt>Reported by</dt>
        <dd>
          <OwnerNames owners={form4.reporting_owners} />
        </dd>
        {form4.transactions.length === 0 && (
          // Filings parsed before transaction lines were stored list only their codes.
          <>
            <dt>Transactions</dt>
            <dd>
              <ul className={styles.codes}>
                {form4.transaction_codes.map((code) => (
                  <li key={code}>
                    <strong>{code}</strong> {TRANSACTION_CODES[code] ?? ''}
                  </li>
                ))}
              </ul>
            </dd>
          </>
        )}
        <dt>Date of the trades</dt>
        <dd>{formatDate(form4.period_of_report)}</dd>
        {form4.is_10b5_1 !== null && (
          <>
            <dt>Trading plan</dt>
            <dd>
              {form4.is_10b5_1
                ? 'Made under a pre-arranged Rule 10b5-1 trading plan'
                : 'Not marked as a Rule 10b5-1 trading plan'}
            </dd>
          </>
        )}
      </dl>
      {form4.transactions.length > 0 && (
        <>
          <h3>Transactions</h3>
          <Form4Transactions transactions={form4.transactions} />
        </>
      )}
    </Section>
  )
}
