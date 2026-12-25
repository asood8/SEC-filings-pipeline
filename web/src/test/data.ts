import type {
  CallSummary,
  Filing,
  FilingDetail,
  Follows,
  Form4Transaction,
  InsiderActivity,
  InsiderTrade,
  ReportingOwner,
  TimelineScore,
} from '../api/client'

// A Form 4 reporting owner's relationship fields when no box is ticked.
const NO_ROLE = {
  relationship: null,
  is_director: false,
  is_officer: false,
  officer_title: null,
  is_ten_percent_owner: false,
  is_other: false,
  other_text: null,
} satisfies Partial<ReportingOwner>

// Form 4 reporting owners as the API returns them (real names, CIKs, and relationships from
// EDGAR).
export const COOK: ReportingOwner = {
  cik: 1214156,
  name: 'COOK TIMOTHY D',
  display_name: 'Timothy D Cook',
  ...NO_ROLE,
  relationship: 'Executive Chair, Director',
  is_director: true,
  is_officer: true,
  officer_title: 'Executive Chair',
}
export const BERKSHIRE: ReportingOwner = {
  cik: 1067983,
  name: 'BERKSHIRE HATHAWAY INC',
  display_name: 'Berkshire Hathaway Inc',
  ...NO_ROLE,
  relationship: '10% owner',
  is_ten_percent_owner: true,
}
export const BUFFETT: ReportingOwner = {
  cik: 315090,
  name: 'BUFFETT WARREN E',
  display_name: 'Warren E Buffett',
  ...NO_ROLE,
  relationship: '10% owner',
  is_ten_percent_owner: true,
}

export const TANEJA: ReportingOwner = {
  cik: 1771340,
  name: 'Taneja Vaibhav',
  display_name: 'Vaibhav Taneja',
  ...NO_ROLE,
  relationship: 'CFO',
  is_officer: true,
  officer_title: 'Chief Financial Officer',
}

/** An owner from a Form 4 saved before relationships were stored: all null. */
export function withoutRelationship(
  owner: Pick<ReportingOwner, 'cik' | 'name' | 'display_name'>,
): ReportingOwner {
  return {
    ...owner,
    relationship: null,
    is_director: null,
    is_officer: null,
    officer_title: null,
    is_ten_percent_owner: null,
    is_other: null,
    other_text: null,
  }
}

export function filing(overrides: Partial<Filing> = {}): Filing {
  return {
    accession_no: '0000320193-26-000001',
    cik: 320193,
    ticker: 'AAPL',
    company_name: 'Apple Inc.',
    form_type: '8-K',
    filed_at: '2026-09-28',
    accepted_at: '2026-09-28T20:05:00Z',
    status: 'ready',
    headline: 'Apple names Kevan Parekh chief financial officer',
    sec_url: 'https://www.sec.gov/Archives/edgar/data/320193/x.htm',
    amends_accession_no: null,
    amends_filed_at: null,
    timeline_score: null,
    ...overrides,
  }
}

/** An unusual 8-K's score, as the API words it; override fields for others. */
export function timelineScore(
  overrides: Partial<TimelineScore> = {},
): TimelineScore {
  return {
    unusual: true,
    percentile: 1,
    compared_with: 127,
    event: '8-K 5.02',
    expected_per_year: 0.1,
    reason:
      'An 8-K, item 5.02 (Departure of Directors or Certain Officers): at that moment the ' +
      "model expected about one every 10 years, more unusual than any of the company's 127 " +
      'filings before.',
    follows: null,
    ...overrides,
  }
}

/** What came after filings of an unusual one's kind; override fields for others. */
export function follows(overrides: Partial<Follows> = {}): Follows {
  return {
    filings: '8-Ks reporting item 5.01 (Changes in Control of Registrant)',
    cases: 1681,
    companies: 650,
    since: '2006-01-01',
    until: '2024-01-01',
    horizon_days: 90,
    marked: true,
    kinds: [
      {
        filing:
          "a notice ending a security's listing or registration (Form 25 or 15)",
        direction: 'more',
        share: 0.7357,
        share_text: '74%',
        usual: 0.0313,
        usual_text: '3%',
      },
      {
        filing: "an insider's sale (Form 4)",
        direction: 'less',
        share: 0.1262,
        share_text: '13%',
        usual: 0.5638,
        usual_text: '56%',
      },
    ],
    ...overrides,
  }
}

export function filingDetail(
  overrides: Partial<FilingDetail> = {},
): FilingDetail {
  return {
    ...filing(),
    summary: {
      headline: 'Apple names Kevan Parekh chief financial officer',
      summary: 'Apple appointed a new CFO effective January 1.',
      key_points: ['Effective January 1, 2027'],
      provider: 'gemini',
      model: 'gemini-3.5-flash-lite',
      prompt_version: 1,
      created_at: '2026-09-28T21:00:00Z',
      ungrounded_numbers: [],
    },
    form4: null,
    items: ['5.02', '9.01'],
    investor_call: null,
    exhibits: [],
    nearby: [],
    amends: null,
    amended_by: [],
    ...overrides,
  }
}

/** An open-market sale; override fields for other kinds. */
export function form4Transaction(
  overrides: Partial<Form4Transaction> = {},
): Form4Transaction {
  return {
    line: 1,
    is_derivative: false,
    security_title: 'Common Stock',
    transaction_date: '2026-09-08',
    code: 'S',
    shares: 720,
    price_per_share: 77.6,
    acquired_disposed: 'D',
    shares_owned_after: 2460,
    direct_or_indirect: 'D',
    nature_of_ownership: null,
    superseded_by: null,
    ...overrides,
  }
}

const NO_TRADES = { shares: 0, value: 0, unpriced_shares: 0 }

export function insiderActivity(
  overrides: Partial<InsiderActivity> = {},
): InsiderActivity {
  return {
    ticker: 'AAPL',
    days: 90,
    since: '2026-07-10',
    bought: NO_TRADES,
    sold: NO_TRADES,
    bought_planned: NO_TRADES,
    sold_planned: NO_TRADES,
    filings: 0,
    owners: [],
    ...overrides,
  }
}

/** One Form 4's open-market sales (Tim Cook's, from a real filing); override for others. */
export function insiderTrade(
  overrides: Partial<InsiderTrade> = {},
): InsiderTrade {
  return {
    accession_no: '0001140361-26-038674',
    filed_at: '2026-10-05',
    transaction_date: '2026-10-02',
    issuer: { cik: 320193, name: 'Apple Inc.', ticker: 'AAPL' },
    reporting_owners: [COOK],
    side: 'sell',
    shares: 191753,
    value: 63845841.04,
    average_price: 332.9588,
    unpriced_shares: 0,
    is_10b5_1: true,
    ...overrides,
  }
}

/** An earnings call's Q&A summary: one exchange answered, one that failed. */
export function callSummary(overrides: Partial<CallSummary> = {}): CallSummary {
  return {
    id: 7,
    ticker: 'JPM',
    company_name: 'JPMorgan Chase & Co.',
    call_date: '2026-10-13',
    source_url: 'https://www.jpmorganchase.com/ir/3q26-earnings-transcript.pdf',
    headline: 'JPMorgan Chase: deposits, credit and the consumer',
    summary: 'Analysts asked about deposit growth and consumer credit.',
    key_points: ['650,000 net new checking accounts this quarter'],
    exchanges: [
      {
        analyst: 'Matt O’Connor',
        firm: 'Deutsche Bank',
        question: 'How is JPMorgan growing non-interest-bearing deposits?',
        answer:
          'Jeremy Barnum said 650,000 net new checking accounts were opened this quarter.',
        failed: false,
        ungrounded_numbers: [],
      },
      {
        analyst: 'Mike Mayo',
        firm: 'Wells Fargo Securities',
        question: null,
        answer: null,
        failed: true,
        ungrounded_numbers: [],
      },
    ],
    provider: 'ollama',
    model: 'llama3.2:3b',
    prompt_version: 1,
    created_at: '2026-11-04T03:50:00Z',
    ungrounded_numbers: [],
    ungrounded_names: [],
    ...overrides,
  }
}
