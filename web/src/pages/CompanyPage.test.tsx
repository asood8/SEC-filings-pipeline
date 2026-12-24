import { screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { describe, expect, it } from 'vitest'
import { API_BASE_URL } from '../api/client'
import {
  BERKSHIRE,
  BUFFETT,
  COOK,
  callSummary,
  filing,
  insiderActivity,
} from '../test/data'
import { mockApi, renderRoute } from '../test/render'
import { rowText } from '../test/table'

const apple = () => ({
  cik: 320193,
  ticker: 'AAPL',
  name: 'Apple Inc.',
  exchange: 'Nasdaq',
  on_watchlist: true,
  recent_filings: [],
})

describe('CompanyPage', () => {
  it("lists the company's filings", async () => {
    const requests = mockApi({
      '/companies/AAPL': apple,
      '/companies/AAPL/insider-activity': () => insiderActivity(),
      '/filings': () => ({ items: [filing()], next_cursor: null }),
      '/calls': () => ({ since: '2026-10-22', until: '2027-02-19', items: [] }),
    })
    renderRoute('/companies/AAPL')

    expect(
      await screen.findByRole('heading', { name: 'Apple Inc.' }),
    ).toBeInTheDocument()
    expect(document.title).toBe('Apple Inc. (AAPL) · Filingwire')
    expect(
      screen.getByRole('link', {
        name: 'Atom feed of AAPL filings (opens in a new tab)',
      }),
    ).toHaveAttribute('href', `${API_BASE_URL}/feeds/filings.atom?cik=320193`)
    expect(
      await screen.findByRole('link', { name: /Kevan Parekh/ }),
    ).toBeInTheDocument()
    expect(
      requests
        .find((url) => url.pathname === '/filings')
        ?.searchParams.get('cik'),
    ).toBe('320193')
    expect(
      await screen.findByText(
        'No insider purchases or sales of AAPL stock reported in the last 90 days.',
      ),
    ).toBeInTheDocument()
    expect(screen.queryByText('Next call')).not.toBeInTheDocument() // none announced
  })

  it('shows the next announced call with its calendar feed', async () => {
    const requests = mockApi({
      '/companies/AAPL': apple,
      '/companies/AAPL/insider-activity': () => insiderActivity(),
      '/filings': () => ({ items: [], next_cursor: null }),
      '/calls': () => ({
        since: '2026-10-22',
        until: '2027-02-19',
        items: [
          {
            kind: 'Earnings call',
            day: '2026-10-29',
            starts_at: '2026-10-29T17:00:00-04:00',
            webcast_url: 'https://investor.apple.com',
            ticker: 'AAPL',
            company_name: 'Apple Inc.',
            accession_no: '0000320193-26-000050',
          },
        ],
      }),
    })
    renderRoute('/companies/AAPL')

    const line = (
      await screen.findByRole('heading', { name: 'Next call' })
    ).closest('section')!
    expect(line).toHaveTextContent(
      'Next callEarnings call, Oct 29, 2026, 5:00 PM ET · Webcast',
    )
    expect(
      within(line).getByRole('link', { name: 'Announcement' }),
    ).toHaveAttribute('href', '/filings/0000320193-26-000050')
    expect(
      within(line).getByRole('link', {
        name: 'Calendar feed of AAPL calls (opens in a new tab)',
      }),
    ).toHaveAttribute('href', `${API_BASE_URL}/calls.ics?ticker=AAPL`)
    const asked = requests.find((url) => url.pathname === '/calls')!
    expect(asked.searchParams.get('ticker')).toBe('AAPL')
    expect(asked.searchParams.get('days')).toBe('120')
  })

  it('names an unknown company in the title while it loads, then says not found', async () => {
    let answer: (response: Response) => void = () => {}
    mockApi({
      '/companies/ZZZZ': () =>
        new Promise<Response>((resolve) => (answer = resolve)),
    })
    renderRoute('/companies/zzzz')

    await waitFor(() => expect(document.title).toBe('ZZZZ · Filingwire'))
    answer(Response.json({ detail: 'Not Found' }, { status: 404 }))
    expect(
      await screen.findByRole('heading', { name: 'Not found' }),
    ).toBeInTheDocument()
    expect(document.title).toBe('Company not found · Filingwire')
  })

  it('shows insider buying and selling by owner, with totals', async () => {
    const requests = mockApi({
      '/companies/AAPL': apple,
      '/companies/AAPL/insider-activity': () =>
        insiderActivity({
          bought: { shares: 300, value: 144150, unpriced_shares: 0 },
          sold: { shares: 1600.5, value: 551000, unpriced_shares: 500.5 },
          filings: 3,
          owners: [
            {
              reporting_owners: [COOK],
              bought: { shares: 0, value: 0, unpriced_shares: 0 },
              sold: { shares: 1600.5, value: 551000, unpriced_shares: 500.5 },
              filings: 2,
              latest_date: '2026-10-05',
            },
            {
              reporting_owners: [BERKSHIRE, BUFFETT],
              bought: { shares: 300, value: 144150, unpriced_shares: 0 },
              sold: { shares: 0, value: 0, unpriced_shares: 0 },
              filings: 1,
              latest_date: '2026-10-03',
            },
          ],
        }),
      '/filings': () => ({ items: [], next_cursor: null }),
    })
    renderRoute('/companies/AAPL')

    const table = await screen.findByRole('table', {
      name: /Insider purchases and sales by owner/,
    })
    const [, cook, berkshire, total] = within(table).getAllByRole('row')
    expect(rowText(cook)).toEqual([
      'Timothy D Cook (Executive Chair, Director)',
      '—',
      '$551,000* 1,600.5 shares',
      '2',
      'Oct 5, 2026',
    ])
    expect(rowText(berkshire)).toEqual([
      'Berkshire Hathaway Inc (10% owner); Warren E Buffett (10% owner)',
      '$144,150 300 shares',
      '—',
      '1',
      'Oct 3, 2026',
    ])
    // Readable names, with the names as filed on hover.
    expect(within(cook).getByText('Timothy D Cook')).toHaveAttribute(
      'title',
      'As filed: COOK TIMOTHY D',
    )
    // The label shows the title as filed, so there's nothing to add on hover.
    expect(
      within(cook).getByText('(Executive Chair, Director)'),
    ).not.toHaveAttribute('title')
    expect(rowText(total).slice(0, 4)).toEqual([
      'All insiders',
      '$144,150 300 shares',
      '$551,000* 1,600.5 shares',
      '3',
    ])
    expect(screen.getByText(/since Jul 10, 2026/)).toBeInTheDocument()
    expect(
      screen.getByText(/price the filing gives only in a footnote/),
    ).toBeInTheDocument()
    expect(
      requests
        .find((url) => url.pathname === '/companies/AAPL/insider-activity')
        ?.searchParams.get('days'),
    ).toBe('90')
  })

  it('says how much of the selling ran under 10b5-1 plans', async () => {
    mockApi({
      '/companies/AAPL': apple,
      '/companies/AAPL/insider-activity': () =>
        insiderActivity({
          sold: { shares: 1600, value: 800_000, unpriced_shares: 0 },
          sold_planned: { shares: 1500, value: 750_000, unpriced_shares: 0 },
          filings: 2,
          owners: [
            {
              reporting_owners: [COOK],
              bought: { shares: 0, value: 0, unpriced_shares: 0 },
              sold: { shares: 1600, value: 800_000, unpriced_shares: 0 },
              filings: 2,
              latest_date: '2026-10-02',
            },
          ],
        }),
      '/filings': () => ({ items: [], next_cursor: null }),
    })
    renderRoute('/companies/AAPL')
    expect(
      await screen.findByText(
        'Under 10b5-1 plans, set up in advance: 94% of the shares sold.',
      ),
    ).toBeInTheDocument()
  })

  it('says when insider trades are loading', async () => {
    mockApi({
      '/companies/AAPL': apple,
      '/companies/AAPL/insider-activity': () => new Promise(() => {}),
      '/filings': () => ({ items: [], next_cursor: null }),
    })
    renderRoute('/companies/AAPL')

    expect(
      await screen.findByText('Loading insider trades…'),
    ).toBeInTheDocument()
  })

  it("shows the company's latest summarized earnings call", async () => {
    const requests = mockApi({
      '/companies/AAPL': apple,
      '/companies/AAPL/insider-activity': () => insiderActivity(),
      '/filings': () => ({ items: [], next_cursor: null }),
      '/calls': () => ({ since: '2026-10-22', until: '2027-02-19', items: [] }),
      '/call-summaries': () => ({
        items: [
          callSummary({ ticker: 'AAPL', headline: 'Apple: iPhone demand' }),
        ],
      }),
    })
    renderRoute('/companies/AAPL')
    const heading = await screen.findByRole('heading', {
      name: 'Latest earnings call Q&A',
    })
    const section = heading.closest('section')!
    expect(
      within(section).getByRole('link', { name: 'Apple: iPhone demand' }),
    ).toHaveAttribute('href', '/calls/qa/7')
    expect(section).toHaveTextContent("2 analysts' questions")
    const asked = requests.find((url) => url.pathname === '/call-summaries')
    expect(asked?.searchParams.get('ticker')).toBe('AAPL')
    expect(asked?.searchParams.get('limit')).toBe('1')
  })

  const forecast = (forecasts: unknown[]) => ({
    ticker: 'AAPL',
    made_at: forecasts.length ? '2026-12-19T08:12:00Z' : null,
    horizon_days: 90,
    compared_with: null as string | null,
    industry_group:
      'Industrial and commercial machinery and computer equipment',
    forecasts,
  })

  const checked = (expected: number, observed: number) => ({
    since: '2024-01-01',
    until: '2026-07-01',
    forecasts: 50000,
    observed,
    expected,
  })

  const nt10k = {
    type: 'NT 10-K',
    filings: 'notices that an annual report will be late (NT 10-K)',
    chance: 0.0371,
    chance_text: '4%',
    sentence:
      'Notices that an annual report will be late (NT 10-K) followed filing timelines like this one within 90 days in 4% of cases.',
    all_companies: 0.031,
    all_companies_text: '3%',
    industry: 0.012,
    industry_text: '1%',
    earlier: null as number | null,
    earlier_text: null as string | null,
    trend: null as string | null,
    trend_shared: null as boolean | null,
    checked: checked(398.5, 410),
  }
  const px14a6g = {
    ...nt10k,
    type: 'PX14A6G',
    filings:
      'notices of exempt solicitation, usually from shareholders (PX14A6G)',
    chance: 0.26,
    chance_text: '26%',
    all_companies: 0.004,
    all_companies_text: 'under 1%',
    industry: null,
    industry_text: null,
    checked: checked(539.2, 419),
  }
  const item402 = {
    ...nt10k,
    type: '8-K 4.02',
    filings:
      '8-Ks reporting item 4.02 (Non-Reliance on Previously Issued Financial Statements)',
    chance: 0.004,
    chance_text: 'under 1%',
    checked: checked(414.8, 414),
  }

  it('shows the forecasts of rare filings that passed the check, likeliest first', async () => {
    mockApi({
      '/companies/AAPL': apple,
      '/companies/AAPL/insider-activity': () => insiderActivity(),
      '/filings': () => ({ items: [], next_cursor: null }),
      '/companies/AAPL/forecast': () => forecast([nt10k, item402, px14a6g]),
    })
    renderRoute('/companies/AAPL')

    const section = (
      await screen.findByRole('heading', {
        name: 'Rare filings in the next 90 days',
      })
    ).closest('section')!
    const shown = within(section)
    expect(section).toHaveTextContent(
      "How often filing timelines like AAPL's were followed within 90 days by at least one filing of each kind. The line on each bar is how often all companies' 90-day stretches had one.",
    )
    expect(section).toHaveTextContent(
      'its industry group is Industrial and commercial machinery and computer equipment.',
    )
    const table = shown.getByRole('table', { name: /^Rare filings/ })
    expect(
      within(table)
        .getAllByRole('columnheader')
        .map((header) => header.textContent),
    ).toEqual(['Filings', "Like AAPL's", 'All companies', 'Industry group'])
    const body = () => within(table).getAllByRole('rowgroup')[1]
    expect(within(body()).getAllByRole('row').map(rowText)).toEqual([
      [
        'Notices of exempt solicitation, usually from shareholders PX14A6G',
        '26%',
        'under 1%',
        '—',
      ],
      ['Notices that an annual report will be late NT 10-K', '4%', '3%', '1%'],
    ])
    // How such forecasts did, folded away.
    const check = shown.getByRole('table', {
      name: /in the check/,
      hidden: true,
    })
    expect(
      within(check).getAllByRole('row', { hidden: true }).slice(1).map(rowText),
    ).toEqual([
      [
        'Notices of exempt solicitation, usually from shareholders PX14A6G',
        '539',
        '419',
      ],
      ['Notices that an annual report will be late NT 10-K', '399', '410'],
    ])
    expect(section).toHaveTextContent('The other kind of filing: under 1%.')
    expect(section).toHaveTextContent(
      'The check: 50,000 forecasts for all companies from Jan 1, 2024 to Jul 1, 2026.',
    )
    expect(section).toHaveTextContent("aren't investment advice")
    expect(
      shown.getByRole('link', { name: 'How these are made' }),
    ).toHaveAttribute('href', '/about#forecasts')

    const show = shown.getByRole('button', { name: 'Show them' })
    expect(show).toHaveAttribute('aria-expanded', 'false')
    await userEvent.click(show)
    const hide = shown.getByRole('button', { name: 'Hide them' })
    expect(hide).toHaveAttribute('aria-expanded', 'true')
    expect(
      within(body())
        .getAllByRole('row')
        .map((row) => rowText(row)[1]),
    ).toEqual(['26%', '4%', 'under 1%'])
    expect(section).not.toHaveTextContent('The other kind of filing')
    // No forecast from a month before: nothing is said about rising or falling.
    expect(section).not.toHaveTextContent('about a month before')
    expect(section).not.toHaveTextContent(/[▲▼]/)
  })

  it('marks the chances that rose or fell clearly since a month before', async () => {
    mockApi({
      '/companies/AAPL': apple,
      '/companies/AAPL/insider-activity': () => insiderActivity(),
      '/filings': () => ({ items: [], next_cursor: null }),
      '/companies/AAPL/forecast': () => ({
        ...forecast([
          { ...nt10k, earlier: 0.034, earlier_text: '3%', trend: 'steady' },
          {
            ...item402,
            earlier: 0.021,
            earlier_text: '2%',
            trend: 'falling',
          },
          {
            ...px14a6g,
            earlier: 0.09,
            earlier_text: '9%',
            trend: 'rising',
            trend_shared: false,
          },
          {
            ...nt10k,
            type: '10-K/A',
            chance: 0.02,
            chance_text: '2%',
            earlier: 0.006,
            earlier_text: 'under 1%',
            trend: 'rising',
            trend_shared: true, // the season: no arrow
          },
          { ...item402, type: '25', trend: 'steady' },
        ]),
        compared_with: '2026-11-19',
      }),
    })
    renderRoute('/companies/AAPL')

    const section = (
      await screen.findByRole('heading', {
        name: 'Rare filings in the next 90 days',
      })
    ).closest('section')!
    expect(section).toHaveTextContent(
      "▲ and ▼ mark chances that rose or fell clearly since Nov 19, 2026, about a month before, and by more than other companies' did.",
    )
    // One that just fell below 1% stays in view: that it fell is the news.
    expect(
      within(within(section).getAllByRole('rowgroup')[1])
        .getAllByRole('row')
        .map((row) => rowText(row)[1]),
    ).toEqual([
      '▲Up to 26%from 9%',
      '4%',
      '2%up from under 1%, as at most companies',
      '▼Down to under 1%from 2%',
    ])
    expect(section).toHaveTextContent('The other kind of filing: under 1%.')
  })

  it('says so when no chance moved clearly', async () => {
    mockApi({
      '/companies/AAPL': apple,
      '/companies/AAPL/insider-activity': () => insiderActivity(),
      '/filings': () => ({ items: [], next_cursor: null }),
      '/companies/AAPL/forecast': () => ({
        ...forecast([
          { ...nt10k, earlier: 0.034, earlier_text: '3%', trend: 'steady' },
        ]),
        compared_with: '2026-11-19',
      }),
    })
    renderRoute('/companies/AAPL')
    expect(
      await screen.findByText(/None of these chances rose or fell clearly/),
    ).toHaveTextContent('since Nov 19, 2026, about a month before.')
  })

  it('folds every forecast under 1% behind the button, without an industry group', async () => {
    mockApi({
      '/companies/AAPL': apple,
      '/companies/AAPL/insider-activity': () => insiderActivity(),
      '/filings': () => ({ items: [], next_cursor: null }),
      '/companies/AAPL/forecast': () => ({
        ...forecast([item402, { ...item402, type: '25' }]),
        industry_group: null,
      }),
    })
    renderRoute('/companies/AAPL')

    const section = (
      await screen.findByRole('heading', {
        name: 'Rare filings in the next 90 days',
      })
    ).closest('section')!
    const shown = within(section)
    expect(section).toHaveTextContent('All 2 kinds of filing: under 1% each.')
    expect(shown.queryByRole('table')).not.toBeInTheDocument()
    expect(section).not.toHaveTextContent('The check:')
    await userEvent.click(shown.getByRole('button', { name: 'Show them' }))
    expect(
      shown.getAllByRole('columnheader').map((header) => header.textContent),
    ).not.toContain('Industry group')
    expect(
      within(shown.getAllByRole('rowgroup')[1]).getAllByRole('row'),
    ).toHaveLength(2)
    expect(section).not.toHaveTextContent('industry group')
  })

  it('shows no forecasts while none passed the check', async () => {
    const requests = mockApi({
      '/companies/AAPL': apple,
      '/companies/AAPL/insider-activity': () => insiderActivity(),
      '/filings': () => ({ items: [], next_cursor: null }),
      '/companies/AAPL/forecast': () => forecast([]),
    })
    renderRoute('/companies/AAPL')

    await screen.findByRole('heading', { name: 'Apple Inc.' })
    await waitFor(() =>
      expect(
        requests.some((url) => url.pathname === '/companies/AAPL/forecast'),
      ).toBe(true),
    )
    expect(
      screen.queryByRole('heading', { name: /Rare filings/ }),
    ).not.toBeInTheDocument()
  })
})
