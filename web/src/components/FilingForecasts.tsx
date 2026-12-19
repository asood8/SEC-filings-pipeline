import { useQuery } from '@tanstack/react-query'
import { Link } from 'react-router'
import type { FilingForecast } from '../api/client'
import { companyForecastQuery } from '../api/queries'
import { formatDate, formatDayOf } from '../lib/format'

const count = new Intl.NumberFormat('en-US', { maximumFractionDigits: 0 })

/** The timeline model's forecast of a company's rare filings (ADR-0024, phase 5): only the
 * types whose forecasts passed the check on held-out years, each beside its base rates and how
 * the check went. They describe filings, never what the company does. Nothing while loading,
 * on an error, or while no type is shown. */
export function FilingForecasts({ ticker }: { ticker: string }) {
  const query = useQuery(companyForecastQuery(ticker))
  const data = query.data
  if (!data?.made_at || data.forecasts.length === 0) return null
  return (
    <section aria-labelledby="filing-forecasts">
      <h2 id="filing-forecasts">
        Rare filings in the next {data.horizon_days} days
      </h2>
      <p className="muted">
        What the timeline model makes of {ticker}'s filings so far, as of{' '}
        <time dateTime={data.made_at}>{formatDayOf(data.made_at)}</time>. These
        describe filings, not what {ticker} does or will do, and aren't
        investment advice. <Link to="/about#forecasts">How these are made</Link>
      </p>
      <ul>
        {data.forecasts.map((forecast) => (
          <li key={forecast.type}>
            <Forecast forecast={forecast} industryGroup={data.industry_group} />
          </li>
        ))}
      </ul>
    </section>
  )
}

function Forecast({
  forecast,
  industryGroup,
}: {
  forecast: FilingForecast
  industryGroup: string | null
}) {
  const { all_companies_text, industry_text, checked } = forecast
  return (
    <>
      <p>{forecast.sentence}</p>
      <p className="muted">
        {all_companies_text && (
          <>
            For comparison: {all_companies_text} of all companies' 90-day
            stretches had one
            {industry_text && industryGroup && (
              <>
                , and {industry_text} of those of companies in its industry
                group ({industryGroup})
              </>
            )}
            .{' '}
          </>
        )}
        {checked && (
          <>
            Checked on {count.format(checked.forecasts)} forecasts
            {checked.since && checked.until && (
              <>
                {' '}
                from {formatDate(checked.since)} to {formatDate(checked.until)}
              </>
            )}
            : they expected {count.format(checked.expected)} such filings, and{' '}
            {count.format(checked.observed)} came.
          </>
        )}
      </p>
    </>
  )
}
