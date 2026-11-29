import { screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { describe, expect, it } from 'vitest'
import { mockApi, renderRoute } from '../test/render'

const WATCHLIST = {
  items: [
    {
      cik: 320193,
      ticker: 'AAPL',
      name: 'Apple Inc.',
      exchange: 'Nasdaq',
      industry: 'Electronic Computers',
      on_watchlist: true,
    },
    {
      cik: 789019,
      ticker: 'MSFT',
      name: 'Microsoft Corp',
      exchange: 'Nasdaq',
      on_watchlist: true,
    },
  ],
  next_cursor: null,
}

describe('CompaniesPage', () => {
  it('lists the whole watchlist, past the API’s 200 a page', async () => {
    const company = (ticker: string) => ({
      cik: ticker.length,
      ticker,
      name: `${ticker} Corp`,
      exchange: 'NYSE',
      on_watchlist: true,
    })
    const requests = mockApi({
      '/companies': (url) =>
        url.searchParams.get('cursor') === 'page-2'
          ? { items: [company('ZZZ')], next_cursor: null }
          : { items: [company('AAA')], next_cursor: 'page-2' },
    })
    renderRoute('/companies')

    expect(await screen.findByRole('link', { name: /ZZZ/ })).toBeVisible()
    expect(screen.getByRole('link', { name: /AAA/ })).toBeVisible()
    expect(requests.map((r) => r.searchParams.get('limit'))).toEqual([
      '200',
      '200',
    ])
  })

  it('filters the watchlist, telling screen readers how many match', async () => {
    mockApi({ '/companies': () => WATCHLIST })
    renderRoute('/companies')

    expect(await screen.findByRole('link', { name: /AAPL/ })).toHaveAttribute(
      'href',
      '/companies/AAPL',
    )
    expect(screen.getByRole('status')).toHaveTextContent('')

    await userEvent.type(screen.getByLabelText('Filter companies'), 'micro')
    expect(screen.queryByRole('link', { name: /AAPL/ })).not.toBeInTheDocument()
    expect(screen.getByRole('link', { name: /MSFT/ })).toBeInTheDocument()
    expect(screen.getByRole('status')).toHaveTextContent(
      '1 of 2 companies match.',
    )

    await userEvent.type(screen.getByLabelText('Filter companies'), 'z')
    expect(screen.getByText(/No companies match “microz”\./)).toBeVisible()
    expect(screen.getByRole('link', { name: 'Suggest it' })).toHaveAttribute(
      'href',
      '/suggest',
    )
    expect(screen.getByRole('status')).toHaveTextContent(
      '0 of 2 companies match.',
    )
  })

  it('offers to suggest a company it does not follow', async () => {
    mockApi({ '/companies': () => WATCHLIST })
    renderRoute('/companies')

    expect(
      await screen.findByRole('link', { name: 'Suggest a company' }),
    ).toHaveAttribute('href', '/suggest')
    await userEvent.type(screen.getByLabelText('Filter companies'), 'uber')
    // It looks like a ticker, so the form starts with it.
    expect(screen.getByRole('link', { name: 'Suggest it' })).toHaveAttribute(
      'href',
      '/suggest?ticker=UBER',
    )
  })

  it('shows and filters by industry', async () => {
    mockApi({ '/companies': () => WATCHLIST })
    renderRoute('/companies')

    expect(await screen.findByRole('link', { name: /AAPL/ })).toHaveTextContent(
      'Electronic Computers',
    )
    await userEvent.type(screen.getByLabelText('Filter companies'), 'computers')
    expect(screen.getByRole('link', { name: /AAPL/ })).toBeInTheDocument()
    expect(screen.queryByRole('link', { name: /MSFT/ })).not.toBeInTheDocument()
  })
})
