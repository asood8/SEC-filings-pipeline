import { screen, within } from '@testing-library/react'
import { describe, expect, it } from 'vitest'
import {
  filing,
  BERKSHIRE,
  BUFFETT,
  filingDetail,
  form4Transaction,
  TANEJA,
  follows,
  timelineScore,
  withoutRelationship,
} from '../test/data'
import { mockApi, renderRoute } from '../test/render'
import { rowText } from '../test/table'

describe('FilingPage', () => {
  it('shows the summary, 8-K items, and a link to the original', async () => {
    mockApi({ '/filings/0000320193-26-000001': () => filingDetail() })
    renderRoute('/filings/0000320193-26-000001')

    expect(
      await screen.findByRole('heading', { level: 1, name: /Kevan Parekh/ }),
    ).toBeInTheDocument()
    expect(document.title).toBe(
      'Apple names Kevan Parekh chief financial officer · Filingwire',
    )
    expect(screen.getByText('Effective January 1, 2027')).toBeInTheDocument()
    expect(screen.getByText(/Director or officer change/)).toBeInTheDocument()
    const original = screen.getByRole('link', {
      name: 'Read the original on sec.gov (opens in a new tab)',
    })
    expect(original).toHaveAttribute(
      'href',
      'https://www.sec.gov/Archives/edgar/data/320193/x.htm',
    )
    expect(original).toHaveAttribute('target', '_blank')
    expect(screen.getByText(/Summarized by an AI model/)).toBeInTheDocument()
    expect(screen.queryByText(/Check these numbers/)).not.toBeInTheDocument()
    expect(
      screen.queryByText(/As announced in the filing/),
    ).not.toBeInTheDocument()
    expect(
      screen.queryByRole('heading', { name: 'Around the same time' }),
    ).not.toBeInTheDocument() // nothing nearby
    expect(
      screen.queryByRole('heading', { name: 'How unusual' }),
    ).not.toBeInTheDocument() // not scored
  })

  it('says how unusual the filing was for its company', async () => {
    mockApi({
      '/filings/0000320193-26-000001': () =>
        filingDetail({ timeline_score: timelineScore() }),
    })
    renderRoute('/filings/0000320193-26-000001')

    const heading = await screen.findByRole('heading', {
      level: 2,
      name: 'How unusual',
    })
    const section = heading.closest('section')!
    expect(section).toHaveTextContent(
      'Unusual for AAPL. An 8-K, item 5.02 (Departure of Directors or Certain Officers): ' +
        'at that moment the model expected about one every 10 years',
    )
    expect(section).toHaveTextContent('not whether its news is good or bad')
    expect(
      within(section).getByRole('link', { name: 'How it works' }),
    ).toHaveAttribute('href', '/about#unusual-filings')
    expect(screen.getAllByText('Unusual')).toHaveLength(1) // the badge
  })

  describe('what comes after filings like an unusual one', () => {
    const heading = 'What comes after filings like this'
    const show = (score: Parameters<typeof timelineScore>[0]) => {
      mockApi({
        '/filings/0000320193-26-000001': () =>
          filingDetail({ timeline_score: timelineScore(score) }),
      })
      renderRoute('/filings/0000320193-26-000001')
    }

    it('lists what came more and less often than usual', async () => {
      show({ follows: follows() })
      await screen.findByRole('heading', { name: heading })
      const table = screen.getByRole('table', { name: /^Filings that came/ })
      const rows = within(table).getAllByRole('row').slice(1)
      expect(rows.map((row) => row.textContent)).toEqual([
        "A notice ending a security's listing or registration (Form 25 or 15)" +
          '▲more often than usual 74%3%',
        "An insider's sale (Form 4)▼less often than usual 13%56%",
      ])
      expect(
        screen.getByText(/^From 1,681 such filings, 2006 to 2023/),
      ).toHaveTextContent(/aren't a forecast for AAPL/)
      expect(
        screen.getByRole('link', { name: 'How this is counted' }),
      ).toHaveAttribute('href', '/about#what-follows')
    })

    it('says so when nothing stood out', async () => {
      show({
        follows: follows({ filings: 'Form 4s reporting a gift', kinds: [] }),
      })
      await screen.findByRole('heading', { name: heading })
      expect(screen.getByText(/^Nothing in particular/)).toBeInTheDocument()
      expect(
        screen.getByText(/^From 1,681 Form 4s reporting a gift by large US/),
      ).toBeInTheDocument()
    })

    it('says so when there were too few to count', async () => {
      show({ follows: null })
      await screen.findByRole('heading', { name: heading })
      expect(screen.getByText(/too few, or too different/)).toBeInTheDocument()
    })

    it.each([
      ['an ordinary filing', { unusual: false, follows: null }],
      ['a response cached before the API had it', { follows: undefined }],
    ])('shows nothing for %s', async (_name, score) => {
      show(score)
      await screen.findByRole('heading', { name: 'How unusual' })
      expect(
        screen.queryByRole('heading', { name: heading }),
      ).not.toBeInTheDocument()
    })
  })

  it('gives an ordinary score without calling it unusual', async () => {
    mockApi({
      '/filings/0000320193-26-000001': () =>
        filingDetail({
          timeline_score: timelineScore({
            unusual: false,
            percentile: 0.4,
            reason: 'An 8-K, item 5.02: more unusual than 40% of them.',
          }),
        }),
    })
    renderRoute('/filings/0000320193-26-000001')

    const heading = await screen.findByRole('heading', { name: 'How unusual' })
    expect(heading.closest('section')).toHaveTextContent(
      /^How unusualHow it worksAn 8-K, item 5\.02: more unusual than 40% of them\./,
    )
    expect(screen.queryByText('Unusual')).not.toBeInTheDocument()
  })

  it("lists the company's other filings from around the same time", async () => {
    mockApi({
      '/filings/0000320193-26-000001': () =>
        filingDetail({
          nearby: [
            filing({
              accession_no: '0000320193-26-000002',
              form_type: '4',
              headline: 'Timothy D Cook sold 50,000 AAPL shares',
            }),
          ],
        }),
    })
    renderRoute('/filings/0000320193-26-000001')

    const section = (
      await screen.findByRole('heading', { name: 'Around the same time' })
    ).closest('section')!
    expect(
      within(section).getByRole('link', { name: /Timothy D Cook sold/ }),
    ).toHaveAttribute('href', '/filings/0000320193-26-000002')
  })

  it('shows the call an 8-K announces, on Eastern time, with its webcast', async () => {
    mockApi({
      '/filings/0001628280-26-064366': () =>
        filingDetail({
          accession_no: '0001628280-26-064366',
          investor_call: {
            kind: 'Q&A session',
            day: '2026-10-21',
            starts_at: '2026-10-21T16:30:00-05:00', // 4:30 p.m. Central, as filed
            webcast_url: 'https://ir.tesla.com',
          },
        }),
    })
    renderRoute('/filings/0001628280-26-064366')

    const heading = await screen.findByRole('heading', {
      level: 2,
      name: 'Q&A session',
    })
    const section = heading.closest('section')!
    expect(
      within(section).getByText('Oct 21, 2026, 5:30 PM ET'),
    ).toHaveAttribute('dateTime', '2026-10-21T16:30:00-05:00')
    expect(
      within(section).getByRole('link', {
        name: 'Webcast at ir.tesla.com (opens in a new tab)',
      }),
    ).toHaveAttribute('href', 'https://ir.tesla.com')
  })

  it('shows only the day of a call announced without a time or a link', async () => {
    mockApi({
      '/filings/0000796343-26-000144': () =>
        filingDetail({
          accession_no: '0000796343-26-000144',
          investor_call: {
            kind: 'Earnings call',
            day: '2026-09-10',
            starts_at: null,
            webcast_url: null,
          },
        }),
    })
    renderRoute('/filings/0000796343-26-000144')
    const heading = await screen.findByRole('heading', {
      name: 'Earnings call',
    })
    const section = heading.closest('section')!
    expect(within(section).getByText('Sep 10, 2026')).toBeInTheDocument()
    expect(within(section).queryByRole('link')).not.toBeInTheDocument()
  })

  it('flags numbers the grounding check could not find', async () => {
    const detail = filingDetail()
    mockApi({
      '/filings/0000320193-26-000001': () => ({
        ...detail,
        summary: { ...detail.summary!, ungrounded_numbers: ['9.9 billion'] },
      }),
    })
    renderRoute('/filings/0000320193-26-000001')
    expect(await screen.findByText(/Check these numbers/)).toHaveTextContent(
      "Check these numbers against the original: 9.9 billion. They appear in the summary but weren't found in the filing's text.",
    )
    expect(screen.queryByText(/Check these names/)).not.toBeInTheDocument()
  })

  it('flags names the filing never uses', async () => {
    const detail = filingDetail()
    mockApi({
      '/filings/0000320193-26-000001': () => ({
        ...detail,
        summary: { ...detail.summary!, ungrounded_names: ['Whitfield'] },
      }),
    })
    renderRoute('/filings/0000320193-26-000001')
    const note = await screen.findByText(/Check these names/)
    expect(note).toHaveTextContent(
      "Check these names against the original: Whitfield. The summary uses them, but the filing's text doesn't.",
    )
    // Fine print, not a warning box: the summary's own disclaimer already says it may be wrong.
    expect(note).toHaveClass('fine-print')
    expect(note).not.toHaveClass('notice')
  })

  it('explains a Form 4 filed about another company', async () => {
    mockApi({
      '/filings/x': () =>
        filingDetail({
          accession_no: 'x',
          cik: 1067983,
          ticker: 'BRK-B',
          company_name: 'BERKSHIRE HATHAWAY INC',
          form_type: '4',
          items: null,
          summary: null,
          form4: {
            period_of_report: '2026-09-17',
            issuer_cik: 920760,
            issuer_name: 'LENNAR CORP',
            issuer_ticker: 'LEN',
            reporting_owners: [BERKSHIRE, BUFFETT],
            transaction_codes: ['P'],
            is_10b5_1: false,
            transactions: [], // parsed before transaction lines were stored
          },
        }),
    })
    renderRoute('/filings/x')

    const trade = (
      await screen.findByRole('heading', { name: 'Insider trade' })
    ).closest('section')!
    expect(
      within(trade).getByRole('link', { name: 'LENNAR CORP' }),
    ).toHaveAttribute('href', '/companies/LEN')
    expect(within(trade).getByText(/filed by BERKSHIRE/)).toBeInTheDocument()
    expect(
      within(trade).getByText('Reported by').nextElementSibling,
    ).toHaveTextContent(
      'Berkshire Hathaway Inc (10% owner); Warren E Buffett (10% owner)',
    )
    expect(
      within(trade).getByText('Open-market or private purchase'),
    ).toBeInTheDocument()
    expect(within(trade).queryByRole('table')).not.toBeInTheDocument()
    expect(
      within(trade).getByText('Not marked as a Rule 10b5-1 trading plan'),
    ).toBeInTheDocument()
    expect(screen.getByText(/hasn't been summarized yet/)).toBeInTheDocument()
  })

  it('says who reported the trade, with the title as filed on hover', async () => {
    mockApi({
      '/filings/x': () =>
        filingDetail({
          accession_no: 'x',
          cik: 1318605,
          ticker: 'TSLA',
          company_name: 'Tesla, Inc.',
          form_type: '4',
          items: null,
          form4: {
            period_of_report: '2026-09-15',
            issuer_cik: 1318605,
            issuer_name: 'Tesla, Inc.',
            issuer_ticker: 'TSLA',
            reporting_owners: [TANEJA],
            transaction_codes: ['M', 'S'],
            is_10b5_1: true,
            transactions: [form4Transaction()],
          },
        }),
    })
    renderRoute('/filings/x')

    const reporter = (await screen.findByText('Reported by'))
      .nextElementSibling as HTMLElement
    expect(reporter).toHaveTextContent(/^Vaibhav Taneja \(CFO\)$/)
    expect(within(reporter).getByText('(CFO)')).toHaveAttribute(
      'title',
      'Title as filed: Chief Financial Officer',
    )
  })

  it("lists a Form 4's transactions in plain language", async () => {
    mockApi({
      '/filings/x': () =>
        filingDetail({
          accession_no: 'x',
          form_type: '4',
          items: null,
          form4: {
            period_of_report: '2026-09-08',
            issuer_cik: 320193,
            issuer_name: 'Apple Inc.',
            issuer_ticker: 'AAPL',
            // Saved before owner CIKs and relationships were stored.
            reporting_owners: [
              withoutRelationship({
                cik: null,
                name: 'BARTON RICHARD N',
                display_name: 'Richard N Barton',
              }),
            ],
            transaction_codes: ['M', 'S'],
            is_10b5_1: true,
            transactions: [
              form4Transaction(),
              form4Transaction({
                line: 2,
                code: 'M',
                shares: 1060,
                price_per_share: null,
                acquired_disposed: 'A',
                shares_owned_after: 63388,
                direct_or_indirect: 'I',
              }),
              form4Transaction({
                line: 3,
                is_derivative: true,
                security_title: 'Non-Qualified Stock Option (right to buy)',
                code: 'M',
                price_per_share: 0,
                shares_owned_after: 230,
              }),
            ],
          },
        }),
    })
    renderRoute('/filings/x')

    const table = await screen.findByRole('table', {
      name: 'Transactions reported in this filing',
    })
    // A wide table scrolls inside a region keyboard users can focus and scroll.
    expect(
      screen.getByRole('region', {
        name: 'Transactions reported in this filing',
      }),
    ).toHaveAttribute('tabindex', '0')
    expect(within(table).getAllByRole('columnheader')).toHaveLength(8)
    const [, sale, exercise, option] = within(table).getAllByRole('row')
    expect(within(sale).getByRole('rowheader')).toHaveTextContent(
      'Open-market or private sale',
    )
    expect(rowText(sale)).toEqual([
      'Open-market or private sale',
      'Sep 8, 2026',
      'Common Stock',
      'disposed of −720',
      '$77.60',
      '$55,872',
      '2,460',
      'Direct',
    ])
    expect(rowText(exercise)).toEqual([
      'Exercise or conversion of a derivative',
      'Sep 8, 2026',
      'Common Stock',
      'acquired +1,060',
      '—', // price only in a footnote
      '—',
      '63,388',
      'Indirect',
    ])
    expect(within(option).getByText('Derivative')).toBeInTheDocument()
    expect(rowText(option).slice(3, 6)).toEqual([
      'disposed of −720',
      '$0.00',
      '$0.00',
    ])
    expect(
      screen.getByText(/gives the price only in a footnote/),
    ).toBeInTheDocument()
    // No relationship is known for an owner saved before they were stored.
    expect(
      screen.getByText('Reported by').nextElementSibling,
    ).toHaveTextContent(/^Richard N Barton$/)
    // The table replaces the list of codes.
    expect(
      screen.queryByText('Transactions', { selector: 'dt' }),
    ).not.toBeInTheDocument()
  })

  it('says what an amendment amends, with a link to it', async () => {
    const original = filing({
      accession_no: '0001193125-26-014384',
      form_type: '4',
      filed_at: '2026-01-15',
      headline: 'John Kent Walker received 47,574 GOOGL shares',
    })
    mockApi({
      '/filings/0001193125-26-061630': () =>
        filingDetail({
          accession_no: '0001193125-26-061630',
          form_type: '4/A',
          items: null,
          amends_accession_no: original.accession_no,
          amends_filed_at: '2026-01-15',
          amends: original,
        }),
    })
    renderRoute('/filings/0001193125-26-061630')

    const notice = (await screen.findByText(/This is an amendment/))
      .parentElement as HTMLElement
    expect(notice).toHaveTextContent(
      'This is an amendment. It amends the Form 4 filed on Jan 15, 2026.',
    )
    expect(
      within(notice).getByRole('link', {
        name: 'the Form 4 filed on Jan 15, 2026',
      }),
    ).toHaveAttribute('href', '/filings/0001193125-26-014384')
    expect(screen.getByText('Form 4/A', { selector: '.badge' })).toBeVisible()
  })

  it("says when an amendment's original isn't collected", async () => {
    mockApi({
      '/filings/a': () =>
        filingDetail({
          accession_no: 'a',
          form_type: '8-K/A',
          amends_filed_at: '2023-03-28',
        }),
    })
    renderRoute('/filings/a')
    expect((await screen.findByText(/This is an amendment/)).textContent).toBe(
      "This is an amendment. It amends the 8-K filed on Mar 28, 2023, which isn't among the filings collected here.",
    )
    expect(screen.queryByRole('link', { name: /filed on/ })).toBeNull()
  })

  it('says an amendment amends an earlier filing when it gives no date', async () => {
    mockApi({
      '/filings/b': () =>
        filingDetail({ accession_no: 'b', form_type: '8-K/A' }),
    })
    renderRoute('/filings/b')
    expect((await screen.findByText(/This is an amendment/)).textContent).toBe(
      'This is an amendment. It amends an earlier 8-K.',
    )
  })

  it('marks the lines a later amendment restates', async () => {
    const amendment = filing({
      accession_no: '0001193125-26-061630',
      form_type: '4/A',
      filed_at: '2026-02-20',
    })
    mockApi({
      '/filings/x': () =>
        filingDetail({
          accession_no: 'x',
          form_type: '4',
          items: null,
          amended_by: [amendment],
          form4: {
            period_of_report: '2026-09-08',
            issuer_cik: 320193,
            issuer_name: 'Apple Inc.',
            issuer_ticker: 'AAPL',
            reporting_owners: [TANEJA],
            transaction_codes: ['S'],
            is_10b5_1: null,
            transactions: [
              form4Transaction({ superseded_by: amendment.accession_no }),
              form4Transaction({ line: 2, shares: 100 }),
            ],
          },
        }),
    })
    renderRoute('/filings/x')

    const notice = (await screen.findByText(/Amended later by/))
      .parentElement as HTMLElement
    expect(notice).toHaveTextContent(
      'Amended later by the Form 4/A filed on Feb 20, 2026. Lines an amendment restates are marked below; insider totals count its lines instead.',
    )
    const table = screen.getByRole('table', {
      name: 'Transactions reported in this filing',
    })
    const [, restated, current] = within(table).getAllByRole('row')
    expect(within(restated).getByRole('rowheader')).toHaveTextContent(
      'Open-market or private saleRestated by the amendment',
    )
    expect(
      within(restated).getByRole('link', { name: 'the amendment' }),
    ).toHaveAttribute('href', '/filings/0001193125-26-061630')
    expect(within(current).queryByText(/Restated by/)).toBeNull()
    expect(screen.getByText(/^Restated lines:/)).toBeInTheDocument()
  })

  it('shows not found for an unknown filing', async () => {
    mockApi({})
    renderRoute('/filings/nope')
    expect(
      await screen.findByRole('heading', { name: 'Not found' }),
    ).toBeInTheDocument()
    expect(document.title).toBe('Filing not found · Filingwire')
  })
})
