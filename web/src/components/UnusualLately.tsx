import { useInfiniteQuery } from '@tanstack/react-query'
import { Link } from 'react-router'
import type { Filing } from '../api/client'
import { filingsQuery } from '../api/queries'
import { formatDate, formLabel } from '../lib/format'
import styles from './UnusualLately.module.css'

const SHOWN = 3

/** The latest 8-Ks that were unusual for their company, above the feed: the news a routine list
 * buries. The newest ones, not the most unusual: companies aren't ranked by the model. Nothing
 * when there are none, or on an error (the feed below says what's wrong). */
export function UnusualLately() {
  const query = useInfiniteQuery(
    filingsQuery({ formType: '8-K', unusual: true }),
  )
  const filings = query.data?.pages[0]?.items.slice(0, SHOWN)
  if (query.isError || filings?.length === 0) return null
  return (
    <section aria-labelledby="unusual-lately" className={styles.section}>
      <div className={styles.head}>
        <h2 id="unusual-lately">Unusual lately</h2>
        <Link to="/?unusual=1">All unusual filings</Link>
      </div>
      <ul className={styles.list}>
        {filings?.map((filing) => (
          <li key={filing.accession_no}>
            <p className={styles.meta}>
              <Link
                to={`/companies/${filing.ticker}`}
                className={styles.ticker}
              >
                {filing.ticker}
              </Link>{' '}
              <time dateTime={filing.filed_at}>
                {formatDate(filing.filed_at)}
              </time>
            </p>
            <Link
              to={`/filings/${filing.accession_no}`}
              className={styles.headline}
            >
              {filing.headline ?? `${formLabel(filing.form_type)} filing`}
            </Link>
            <p className={styles.why}>{rarity(filing)}</p>
          </li>
        ))}
      </ul>
    </section>
  )
}

/** "Rarer than 99% of the company's 127 filings before it." Rounded down, as the API words it. */
function rarity({ timeline_score: score }: Filing): string {
  if (!score) return ''
  const percent = Math.floor(score.percentile * 100 + 1e-7)
  return `Rarer than ${percent}% of the company\u2019s ${score.compared_with} filings before it.`
}
