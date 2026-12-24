import { useQuery } from '@tanstack/react-query'
import { useState } from 'react'
import { Link } from 'react-router'
import type { Company } from '../api/client'
import { watchlistQuery } from '../api/queries'
import { ErrorMessage, Loading } from '../components/QueryStatus'
import { Section } from '../components/Section'
import styles from './CompaniesPage.module.css'
import { usePageTitle } from '../lib/usePageTitle'

/** Looks like a stock ticker (AAPL, BRK.B), so the suggestion form can start with it. */
const TICKER = /^[A-Za-z]{1,5}([.-][A-Za-z]{1,2})?$/

export function CompaniesPage() {
  const query = useQuery(watchlistQuery())
  const [filter, setFilter] = useState('')
  usePageTitle('Companies')

  const needle = filter.trim().toLowerCase()
  const companies = (query.data?.items ?? []).filter(
    (company) =>
      company.ticker.toLowerCase().includes(needle) ||
      company.name.toLowerCase().includes(needle) ||
      Boolean(company.industry?.toLowerCase().includes(needle)),
  )

  return (
    <>
      <h1>Companies</h1>
      <p className="lede">
        The watchlist: every new filing from these companies is collected and
        summarized. Missing one? <Link to="/suggest">Suggest a company</Link>.
      </p>
      <p>
        <label htmlFor="company-filter" className="visually-hidden">
          Filter companies
        </label>
        <input
          id="company-filter"
          className={styles.filter}
          type="search"
          placeholder="Filter by name, ticker, or industry"
          value={filter}
          onChange={(event) => setFilter(event.target.value)}
        />
      </p>
      {/* Tells screen readers how many companies the filter left, as they type. */}
      <p role="status" className="visually-hidden">
        {needle && query.data
          ? `${companies.length} of ${query.data.items.length} companies match.`
          : ''}
      </p>
      {!needle && companies.length > 0 && (
        <nav aria-label="Letters" className={styles.letters}>
          {letters(companies).map(([letter]) => (
            <Link key={letter} to={`#letter-${letter}`}>
              {letter}
            </Link>
          ))}
        </nav>
      )}
      {query.isPending ? (
        <Loading />
      ) : query.isError ? (
        <ErrorMessage error={query.error} />
      ) : companies.length === 0 ? (
        <p className="muted">
          No companies match “{filter}”.{' '}
          <Link
            to={
              TICKER.test(filter.trim())
                ? `/suggest?ticker=${encodeURIComponent(filter.trim().toUpperCase())}`
                : '/suggest'
            }
          >
            Suggest it
          </Link>
          .
        </p>
      ) : (
        letters(companies).map(([letter, group]) => (
          <Section key={letter} title={letter} id={`letter-${letter}`}>
            <ul className={styles.list}>
              {group.map((company) => (
                <li key={company.cik}>
                  <Link
                    to={`/companies/${company.ticker}`}
                    className={styles.company}
                  >
                    <span className={styles.ticker}>{company.ticker}</span>
                    <span className={styles.name}>
                      {company.name}
                      {company.industry && (
                        <span className={styles.industry}>
                          {' '}
                          {company.industry}
                        </span>
                      )}
                    </span>
                  </Link>
                </li>
              ))}
            </ul>
          </Section>
        ))
      )}
    </>
  )
}

/** The companies under their tickers' first letters, in the order given. */
function letters(companies: Company[]): [string, Company[]][] {
  const groups = new Map<string, Company[]>()
  for (const company of companies) {
    const letter = company.ticker.charAt(0)
    groups.set(letter, [...(groups.get(letter) ?? []), company])
  }
  return [...groups]
}
