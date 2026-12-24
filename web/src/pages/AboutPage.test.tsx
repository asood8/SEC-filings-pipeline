import { screen, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { describe, expect, it } from 'vitest'
import { mockApi, renderRoute } from '../test/render'

describe('AboutPage', () => {
  it('says where the data comes from, how fresh it is, and its limits', async () => {
    mockApi({})
    renderRoute('/about')

    expect(
      await screen.findByRole('heading', {
        level: 1,
        name: 'About Filingwire',
      }),
    ).toBeInTheDocument()
    expect(document.title).toBe('About · Filingwire')
    for (const name of [
      'What it covers',
      'Where the data comes from',
      'How fresh it is',
      'How summaries are written',
      'Unusual filings',
      'What comes after unusual filings',
      'Forecasts of rare filings',
      'Limits',
    ])
      expect(
        screen.getByRole('heading', { level: 2, name }),
      ).toBeInTheDocument()

    const edgar = screen.getByRole('link', { name: /SEC EDGAR/ })
    expect(edgar).toHaveAttribute('href', 'https://www.sec.gov/edgar/search/')
    expect(edgar).toHaveAttribute('target', '_blank')
    expect(screen.getByText(/every 10 minutes/)).toBeInTheDocument()
    expect(screen.getByText(/isn't affiliated with/)).toBeInTheDocument()
    expect(screen.getByText(/Built with Llama\./)).toBeInTheDocument()
    expect(
      screen.getByText(/the top 1% for 8-Ks, the top\s+5% for Form 4s/),
    ).toBeInTheDocument()
    expect(screen.getByText(/isn.t necessarily bad news/)).toBeInTheDocument()
    // The filing pages link this explanation by its id.
    expect(
      screen.getByRole('heading', {
        level: 2,
        name: 'What comes after unusual filings',
      }),
    ).toHaveAttribute('id', 'what-follows')
    // The company pages link the forecasts' explanation by its id.
    expect(
      screen.getByRole('heading', {
        level: 2,
        name: 'Forecasts of rare filings',
      }),
    ).toHaveAttribute('id', 'forecasts')
    expect(
      screen.getByText(/Forecasts are never sent as alerts/),
    ).toBeInTheDocument()
    expect(
      screen.getByText(/Nothing on this site is investment advice\./),
    ).toBeInTheDocument()
  })

  it('is linked from the footer of every page', async () => {
    mockApi({ '/filings': () => ({ items: [], next_cursor: null }) })
    renderRoute('/')
    await screen.findByText('No filings yet.')

    const footer = screen.getByRole('contentinfo')
    await userEvent.click(within(footer).getByRole('link', { name: 'About' }))
    expect(
      await screen.findByRole('heading', {
        level: 1,
        name: 'About Filingwire',
      }),
    ).toHaveFocus()
  })
})
