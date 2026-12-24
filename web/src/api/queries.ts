import {
  infiniteQueryOptions,
  keepPreviousData,
  queryOptions,
} from '@tanstack/react-query'
import { api, unwrap, type Company, type TradeSide } from './client'

const PAGE_SIZE = 25

export type FilingFilters = {
  formType?: string
  cik?: number
  item?: string
  /** Only the filings the timeline model found unusual for their company. */
  unusual?: boolean
  /** Only unusual ones of a kind often followed by some other filing: those marked with ▲. */
  followed?: boolean
}

export const filingsQuery = ({
  formType,
  cik,
  item,
  unusual,
  followed,
}: FilingFilters) =>
  infiniteQueryOptions({
    queryKey: ['filings', { formType, cik, item, unusual, followed }],
    queryFn: ({ pageParam }) =>
      unwrap(
        api.GET('/filings', {
          params: {
            query: {
              form_type: formType,
              cik,
              item,
              unusual: unusual || undefined,
              followed: followed || undefined,
              cursor: pageParam,
              limit: PAGE_SIZE,
            },
          },
        }),
      ),
    initialPageParam: undefined as string | undefined,
    getNextPageParam: (page) => page.next_cursor ?? undefined,
  })

export const filingQuery = (accessionNo: string) =>
  queryOptions({
    queryKey: ['filing', accessionNo],
    queryFn: () =>
      unwrap(
        api.GET('/filings/{accession_no}', {
          params: { path: { accession_no: accessionNo } },
        }),
      ),
  })

// The API returns at most 200 companies a page, and the watchlist is longer (300 since
// 2026-11-21): every page, so the Companies page, the alert form and search see all of it.
const WATCHLIST_PAGE = 200
const WATCHLIST_MAX_PAGES = 10

export const watchlistQuery = () =>
  queryOptions({
    queryKey: ['companies', 'watchlist'],
    queryFn: async () => {
      const items: Company[] = []
      let cursor: string | undefined
      for (let page = 0; page < WATCHLIST_MAX_PAGES; page++) {
        const result = await unwrap(
          api.GET('/companies', {
            params: {
              query: { watchlist: true, limit: WATCHLIST_PAGE, cursor },
            },
          }),
        )
        items.push(...result.items)
        if (!result.next_cursor) break
        cursor = result.next_cursor
      }
      return { items, next_cursor: null }
    },
  })

export const companyQuery = (ticker: string) =>
  queryOptions({
    queryKey: ['company', ticker.toUpperCase()],
    queryFn: () =>
      unwrap(api.GET('/companies/{ticker}', { params: { path: { ticker } } })),
  })

export const insiderActivityQuery = (ticker: string, days: number) =>
  queryOptions({
    queryKey: ['insider-activity', ticker.toUpperCase(), days],
    queryFn: () =>
      unwrap(
        api.GET('/companies/{ticker}/insider-activity', {
          params: { path: { ticker }, query: { days } },
        }),
      ),
  })

export const companyForecastQuery = (ticker: string) =>
  queryOptions({
    queryKey: ['company-forecast', ticker.toUpperCase()],
    queryFn: () =>
      unwrap(
        api.GET('/companies/{ticker}/forecast', {
          params: { path: { ticker } },
        }),
      ),
  })

export const insiderTradesQuery = (
  side: TradeSide,
  days: number,
  includePlanned = true,
) =>
  queryOptions({
    queryKey: ['insider-trades', side, days, includePlanned],
    queryFn: () =>
      unwrap(
        api.GET('/insider-trades', {
          params: {
            // Sent only when leaving plans out, the API's default being to include them.
            query: {
              side,
              days,
              include_planned: includePlanned ? undefined : false,
            },
          },
        }),
      ),
  })

export const callsQuery = (days: number, ticker?: string) =>
  queryOptions({
    queryKey: ['calls', days, ticker],
    queryFn: () =>
      unwrap(api.GET('/calls', { params: { query: { days, ticker } } })),
  })

/** Summaries of past earnings calls' Q&A, newest call first (all companies, or one). */
export const callSummariesQuery = (limit: number, ticker?: string) =>
  queryOptions({
    queryKey: ['call-summaries', limit, ticker],
    queryFn: () =>
      unwrap(
        api.GET('/call-summaries', { params: { query: { limit, ticker } } }),
      ),
  })

export const callSummaryQuery = (id: number) =>
  queryOptions({
    queryKey: ['call-summary', id],
    queryFn: () =>
      unwrap(
        api.GET('/call-summaries/{transcript_id}', {
          params: { path: { transcript_id: id } },
        }),
      ),
  })

export type SearchMode = 'hybrid' | 'keyword' | 'semantic'
export type SearchParams = {
  q: string
  mode: SearchMode
  formType?: string
  /** Only filings filed on or after this date (YYYY-MM-DD). */
  since?: string
}

/** The most results one search returns. */
export const SEARCH_LIMIT = 30

export const searchQuery = ({ q, mode, formType, since }: SearchParams) =>
  queryOptions({
    queryKey: ['search', { q, mode, formType, since }],
    queryFn: () =>
      unwrap(
        api.GET('/search', {
          params: {
            query: { q, mode, form_type: formType, since, limit: SEARCH_LIMIT },
          },
        }),
      ),
    enabled: q.trim().length > 0,
    // Keep showing the previous results while a new search loads.
    placeholderData: keepPreviousData,
  })
