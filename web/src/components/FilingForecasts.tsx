import { useQuery } from '@tanstack/react-query'
import { useState } from 'react'
import { Link } from 'react-router'
import type { FilingForecast } from '../api/client'
import { companyForecastQuery } from '../api/queries'
import { formatDate, formatDayOf } from '../lib/format'
import { DataTable } from './DataTable'
import styles from './DataTable.module.css'
import { DirectionArrow } from './DirectionArrow'

const count = new Intl.NumberFormat('en-US', { maximumFractionDigits: 0 })

/** Shown from 1% up, or when it just fell below; the rest read "under 1%" and wait behind a
 * button. */
const SHOWN_FROM = 0.01

const inView = (forecast: FilingForecast) =>
  forecast.chance >= SHOWN_FROM || (moved(forecast) && !forecast.trend_shared)

/** The timeline model's forecast of a company's rare filings (ADR-0024, phase 5): only the
 * types whose forecasts passed the check on held-out years, likeliest first, each beside its
 * base rates and how the check went. They describe filings, never what the company does.
 * Nothing while loading, on an error, or while no type is shown. */
export function FilingForecasts({ ticker }: { ticker: string }) {
  const query = useQuery(companyForecastQuery(ticker))
  const [showAll, setShowAll] = useState(false)
  const data = query.data
  if (!data?.made_at || data.forecasts.length === 0) return null
  const days = data.horizon_days
  const industry = data.industry_group
  // A stable sort: equal chances keep the API's order.
  const sorted = [...data.forecasts].sort((a, b) => b.chance - a.chance)
  const likelier = sorted.filter(inView)
  const under = sorted.length - likelier.length
  const rows = showAll ? sorted : likelier
  const checked = sorted.find((forecast) => forecast.checked)?.checked
  return (
    <section aria-labelledby="filing-forecasts">
      <h2 id="filing-forecasts">Rare filings in the next {days} days</h2>
      <p className="muted">
        What the timeline model makes of {ticker}'s filings so far, as of{' '}
        <time dateTime={data.made_at}>{formatDayOf(data.made_at)}</time>. These
        describe filings, not what {ticker} does or will do, and aren't
        investment advice. <Link to="/about#forecasts">How these are made</Link>
      </p>
      <p>
        How often filing timelines like {ticker}'s were followed within {days}{' '}
        days by at least one filing of each kind, beside how often all
        companies' {days}-day stretches had one
        {industry && (
          <>, and those of companies in its industry group ({industry})</>
        )}
        .
      </p>
      {data.compared_with && (
        <p>
          {sorted.some(moved) ? (
            <>
              ▲ and ▼ mark chances that rose or fell clearly since{' '}
              <time dateTime={data.compared_with}>
                {formatDate(data.compared_with)}
              </time>
              , about a month before, and by more than other companies&apos;
              did.
            </>
          ) : (
            <>
              None of these chances rose or fell clearly since{' '}
              <time dateTime={data.compared_with}>
                {formatDate(data.compared_with)}
              </time>
              , about a month before.
            </>
          )}
        </p>
      )}
      {rows.length > 0 && (
        <DataTable
          caption={`Rare filings in the next ${days} days: timelines like ${ticker}'s, the shares for all companies${industry ? ' and its industry group' : ''}, and the check`}
        >
          <thead role="rowgroup">
            <tr role="row">
              <th scope="col" role="columnheader">
                Filings
              </th>
              <th scope="col" role="columnheader" className={styles.number}>
                Like {ticker}'s
              </th>
              <th scope="col" role="columnheader" className={styles.number}>
                All companies
              </th>
              {industry && (
                <th scope="col" role="columnheader" className={styles.number}>
                  Industry group
                </th>
              )}
              <th scope="col" role="columnheader" className={styles.number}>
                Expected in the check
              </th>
              <th scope="col" role="columnheader" className={styles.number}>
                Came
              </th>
            </tr>
          </thead>
          <tbody role="rowgroup">
            {rows.map((forecast) => (
              <Row
                key={forecast.type}
                forecast={forecast}
                ticker={ticker}
                industry={industry !== null}
              />
            ))}
          </tbody>
        </DataTable>
      )}
      {under > 0 && (
        <p>
          {!showAll && <>{underText(under, likelier.length > 0)} </>}
          <button
            type="button"
            aria-expanded={showAll}
            onClick={() => setShowAll(!showAll)}
          >
            {showAll ? 'Hide them' : 'Show them'}
          </button>
        </p>
      )}
      {checked && rows.length > 0 && (
        <p className={styles.note}>
          The check: {count.format(checked.forecasts)} forecasts for all
          companies
          {checked.since && checked.until && (
            <>
              {' '}
              from {formatDate(checked.since)} to {formatDate(checked.until)}
            </>
          )}
          , years the model never saw. &ldquo;Expected&rdquo; is how many such
          filings they added up to, and &ldquo;came&rdquo; how many did.
        </p>
      )}
    </section>
  )
}

/** Whether the API says the chance rose or fell. Also false for a response cached before it did. */
const moved = (forecast: FilingForecast) =>
  forecast.trend === 'rising' || forecast.trend === 'falling'

/** The chance, and where it came from when it moved: "▲ 8%, from 2%". No arrow when other
 * companies' chances moved as much, as they do with the season: "2%, up from under 1%, as
 * at most companies". */
function Chance({ forecast }: { forecast: FilingForecast }) {
  if (!moved(forecast)) return <>{forecast.chance_text}</>
  const up = forecast.trend === 'rising'
  return (
    <span>
      {!forecast.trend_shared && (
        <>
          <DirectionArrow up={up} label={up ? 'Up to' : 'Down to'} />{' '}
        </>
      )}
      {forecast.chance_text}
      <span className={styles.detail}>
        {forecast.trend_shared
          ? `${up ? 'up' : 'down'} from ${forecast.earlier_text}, as at most companies`
          : `from ${forecast.earlier_text}`}
      </span>
    </span>
  )
}

/** What the button folds away: "The other 14 kinds of filing: under 1% each." */
function underText(under: number, others: boolean): string {
  if (under === 1)
    return others
      ? 'The other kind of filing: under 1%.'
      : 'The one kind of filing: under 1%.'
  return others
    ? `The other ${under} kinds of filing: under 1% each.`
    : `All ${under} kinds of filing: under 1% each.`
}

function Row({
  forecast,
  ticker,
  industry,
}: {
  forecast: FilingForecast
  ticker: string
  industry: boolean
}) {
  const { checked } = forecast
  const none = '—'
  return (
    <tr role="row">
      <th scope="row" role="rowheader">
        {forecast.filings.charAt(0).toUpperCase() + forecast.filings.slice(1)}
      </th>
      <td role="cell" className={styles.number} data-label={`Like ${ticker}'s`}>
        <Chance forecast={forecast} />
      </td>
      <td role="cell" className={styles.number} data-label="All companies">
        {forecast.all_companies_text ?? none}
      </td>
      {industry && (
        <td role="cell" className={styles.number} data-label="Industry group">
          {forecast.industry_text ?? none}
        </td>
      )}
      <td
        role="cell"
        className={styles.number}
        data-label="Expected in the check"
      >
        {checked ? count.format(checked.expected) : none}
      </td>
      <td role="cell" className={styles.number} data-label="Came">
        {checked ? count.format(checked.observed) : none}
      </td>
    </tr>
  )
}
