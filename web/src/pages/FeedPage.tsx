import { useInfiniteQuery } from '@tanstack/react-query'
import { Link, useSearchParams } from 'react-router'
import { filingsFeedUrl } from '../api/client'
import { filingsQuery } from '../api/queries'
import { DirectionArrow } from '../components/DirectionArrow'
import { ExternalLink } from '../components/ExternalLink'
import { PagedFilingList } from '../components/PagedFilingList'
import { ErrorMessage, Loading } from '../components/QueryStatus'
import { UnusualLately } from '../components/UnusualLately'
import { ALERT_8K_ITEMS } from '../lib/alertFilters'
import styles from './FeedPage.module.css'
import { usePageTitle } from '../lib/usePageTitle'

const FORM_FILTERS = [
  { value: '', label: 'All' },
  { value: '4', label: 'Insider trades (Form 4)' },
  { value: '8-K', label: 'Current reports (8-K)' },
]

export function FeedPage() {
  const [params, setParams] = useSearchParams()
  const formType = params.get('form') ?? ''
  // Only 8-Ks report items; the item list is the one alerts offer.
  const item =
    formType === '8-K' &&
    ALERT_8K_ITEMS.some(({ item }) => item === params.get('item'))
      ? params.get('item')!
      : ''
  // Every filing marked with ▲ is an unusual one, so that filter is on with this one.
  const followed = params.get('followed') === '1'
  const unusual = followed || params.get('unusual') === '1'
  const filters = {
    formType: formType || undefined,
    item: item || undefined,
    unusual: unusual || undefined,
    followed: followed || undefined,
  }
  const query = useInfiniteQuery(filingsQuery(filters))
  usePageTitle('Latest filings')
  const feed = filingsFeedUrl(filters)

  /** The filters in the address, always in this order: form, 8-K item, unusual, with a ▲. */
  function show(next: {
    form?: string
    item?: string
    unusual?: boolean
    followed?: boolean
  }) {
    const all = { form: formType, item, unusual, followed, ...next }
    const query: Record<string, string> = {}
    if (all.form) query.form = all.form
    if (all.item) query.item = all.item
    if (all.unusual) query.unusual = '1'
    if (all.followed) query.followed = '1'
    setParams(query, { replace: true })
  }

  return (
    <>
      <h1>Latest filings</h1>
      <p className="lede">
        New SEC filings from a watchlist of well-known public companies, with
        plain-English summaries.
      </p>
      {!formType && !unusual && <UnusualLately />}
      <div className={styles.controls}>
        <fieldset className={styles.filters}>
          <legend className="visually-hidden">Form type</legend>
          {FORM_FILTERS.map((filter) => (
            <label key={filter.value} className={styles.filter}>
              <input
                type="radio"
                name="form"
                value={filter.value}
                checked={formType === filter.value}
                onChange={() => show({ form: filter.value, item: '' })}
              />
              {filter.label}
            </label>
          ))}
        </fieldset>
        {formType === '8-K' && (
          <label className={styles.item}>
            <span className="visually-hidden">What the 8-K reports</span>
            <select
              value={item}
              onChange={(event) => show({ item: event.target.value })}
            >
              <option value="">Any item</option>
              {ALERT_8K_ITEMS.map(({ item, label }) => (
                <option key={item} value={item}>
                  {item} {label}
                </option>
              ))}
            </select>
          </label>
        )}
        <label className={styles.unusual}>
          <input
            type="checkbox"
            checked={unusual}
            onChange={({ target: { checked } }) =>
              show({ unusual: checked, followed: checked && followed })
            }
          />
          Only unusual filings
        </label>
        <label className={styles.unusual}>
          <input
            type="checkbox"
            checked={followed}
            onChange={({ target: { checked } }) =>
              show({ followed: checked, unusual: true })
            }
          />
          <span>
            Only <DirectionArrow up /> often followed by another
          </span>
        </label>
        <Link
          to={followed ? '/about#what-follows' : '/about#unusual-filings'}
          className={styles.what}
        >
          {followed ? 'What does the arrow mean?' : 'What counts as unusual?'}
        </Link>
      </div>

      {query.data ? (
        <PagedFilingList
          pages={query.data.pages}
          hasNextPage={query.hasNextPage}
          isFetchingNextPage={query.isFetchingNextPage}
          fetchNextPage={query.fetchNextPage}
          error={query.error}
          byDay
          empty={
            followed
              ? 'No unusual filings of a kind often followed by another yet.'
              : unusual
                ? 'No unusual filings yet.'
                : 'No filings yet.'
          }
        />
      ) : query.isError ? (
        <ErrorMessage error={query.error} />
      ) : (
        <Loading />
      )}
      <p className={styles.feed}>
        <ExternalLink href={feed}>Atom feed</ExternalLink> Follow new summaries
        {(formType || unusual) && ' matching this filter'} in a feed reader or
        Slack's RSS app by pasting {feed}
      </p>
    </>
  )
}
