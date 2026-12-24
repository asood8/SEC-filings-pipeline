import { screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { describe, expect, it } from 'vitest'
import { API_BASE_URL } from '../api/client'
import { filing, follows, timelineScore } from '../test/data'
import { mockApi, renderRoute } from '../test/render'

describe('FeedPage', () => {
  it('lists filings and loads the next page with the cursor', async () => {
    const requests = mockApi({
      '/filings': (url) =>
        url.searchParams.get('cursor') === 'page-2'
          ? {
              items: [filing({ accession_no: 'b', headline: 'Second page' })],
              next_cursor: null,
            }
          : {
              items: [
                filing({ accession_no: 'a' }),
                filing({ accession_no: 'p', form_type: '4', headline: null }),
              ],
              next_cursor: 'page-2',
            },
    })
    renderRoute('/')

    expect(
      await screen.findByRole('link', { name: /Kevan Parekh/ }),
    ).toHaveAttribute('href', '/filings/a')
    expect(document.title).toBe('Latest filings · Filingwire')
    expect(
      screen.getByText('Form 4 filing, summary pending'),
    ).toBeInTheDocument()

    await userEvent.click(screen.getByRole('button', { name: 'Load more' }))
    // Focus moves to the first new filing (the button is gone after the last page).
    await waitFor(() =>
      expect(screen.getByRole('link', { name: 'Second page' })).toHaveFocus(),
    )
    expect(
      screen.queryByRole('button', { name: 'Load more' }),
    ).not.toBeInTheDocument()
    expect(requests.at(-1)?.searchParams.get('cursor')).toBe('page-2')
  })

  it('filters by form type', async () => {
    const requests = mockApi({
      '/filings': () => ({ items: [], next_cursor: null }),
    })
    const router = renderRoute('/')
    await screen.findByText('No filings yet.')
    expect(
      screen.getByRole('link', { name: 'Atom feed (opens in a new tab)' }),
    ).toHaveAttribute('href', `${API_BASE_URL}/feeds/filings.atom`)

    await userEvent.click(screen.getByLabelText('Insider trades (Form 4)'))
    await screen.findByText('No filings yet.')
    expect(router.state.location.search).toBe('?form=4')
    expect(requests.at(-1)?.searchParams.get('form_type')).toBe('4')
    // The feed link follows the filter.
    expect(
      screen.getByRole('link', { name: 'Atom feed (opens in a new tab)' }),
    ).toHaveAttribute('href', `${API_BASE_URL}/feeds/filings.atom?form_type=4`)
  })

  it('filters 8-Ks by what they report, and the feed link follows', async () => {
    const requests = mockApi({
      '/filings': () => ({ items: [], next_cursor: null }),
    })
    const router = renderRoute('/?form=8-K')
    await screen.findByText('No filings yet.')

    await userEvent.selectOptions(
      screen.getByLabelText('What the 8-K reports'),
      '5.02 Director or officer change; compensation',
    )
    await waitFor(() =>
      expect(requests.at(-1)?.searchParams.get('item')).toBe('5.02'),
    )
    expect(requests.at(-1)?.searchParams.get('form_type')).toBe('8-K')
    expect(router.state.location.search).toBe('?form=8-K&item=5.02')
    expect(
      screen.getByRole('link', { name: 'Atom feed (opens in a new tab)' }),
    ).toHaveAttribute(
      'href',
      `${API_BASE_URL}/feeds/filings.atom?form_type=8-K&item=5.02`,
    )

    // Another form type drops the item, and its choice.
    await userEvent.click(screen.getByLabelText('Insider trades (Form 4)'))
    expect(router.state.location.search).toBe('?form=4')
    expect(
      screen.queryByLabelText('What the 8-K reports'),
    ).not.toBeInTheDocument()
  })

  it('marks unusual filings', async () => {
    mockApi({
      '/filings': () => ({
        items: [
          filing({ accession_no: 'a', timeline_score: timelineScore() }),
          filing({
            accession_no: 'b',
            headline: 'An ordinary one',
            timeline_score: timelineScore({ unusual: false, percentile: 0.4 }),
          }),
          filing({ accession_no: 'c', headline: 'Not scored' }),
        ],
        next_cursor: null,
      }),
    })
    renderRoute('/')
    const items = (await screen.findAllByRole('listitem')).map(
      (item) => within(item).queryByText('Unusual') !== null,
    )
    expect(items).toEqual([true, false, false])
  })

  it('says what tends to follow filings like an unusual one', async () => {
    const [ends, sale] = follows().kinds
    const kinds = {
      a: [sale, ends],
      b: [],
      c: [{ ...ends, share: 0.09, share_text: '9%' }], // hardly a direction
      d: [sale], // only something that came less often
    }
    mockApi({
      '/filings': () => ({
        items: [
          ...Object.entries(kinds).map(([accession_no, listed]) =>
            filing({
              accession_no,
              timeline_score: timelineScore({
                follows: follows({ kinds: listed }),
              }),
            }),
          ),
          filing({ accession_no: 'e', timeline_score: timelineScore() }),
        ],
        next_cursor: null,
      }),
    })
    renderRoute('/')
    const items = await screen.findAllByRole('listitem')
    expect(
      items.map(
        (item) => within(item).queryByText(/follow/)?.textContent ?? null,
      ),
    ).toEqual([
      "▲ More often followed by a notice ending a security's listing or registration " +
        '(Form 25 or 15): 74% of cases, 3% usually',
      'Nothing in particular tends to follow filings like this.',
      null,
      null,
      null,
    ])
  })

  it('shows only unusual filings, keeping the other filters', async () => {
    const requests = mockApi({
      '/filings': () => ({ items: [], next_cursor: null }),
    })
    const router = renderRoute('/?form=8-K&item=5.02')
    await screen.findByText('No filings yet.')

    await userEvent.click(screen.getByLabelText('Only unusual filings'))
    await screen.findByText('No unusual filings yet.')
    expect(router.state.location.search).toBe('?form=8-K&item=5.02&unusual=1')
    expect(requests.at(-1)?.searchParams.get('unusual')).toBe('true')
    expect(requests.at(-1)?.searchParams.get('item')).toBe('5.02')
    expect(
      screen.getByRole('link', { name: 'Atom feed (opens in a new tab)' }),
    ).toHaveAttribute(
      'href',
      `${API_BASE_URL}/feeds/filings.atom?form_type=8-K&item=5.02&unusual=true`,
    )
    expect(
      screen.getByRole('link', { name: 'What counts as unusual?' }),
    ).toHaveAttribute('href', '/about#unusual-filings')

    // Another form keeps it; unticking it leaves the rest.
    await userEvent.click(screen.getByLabelText('Insider trades (Form 4)'))
    expect(router.state.location.search).toBe('?form=4&unusual=1')
    await userEvent.click(screen.getByLabelText('Only unusual filings'))
    expect(router.state.location.search).toBe('?form=4')
    await waitFor(() =>
      expect(requests.at(-1)?.searchParams.has('unusual')).toBe(false),
    )
  })

  it('keeps the filings loaded so far when the next page fails', async () => {
    mockApi({
      '/filings': (url) =>
        url.searchParams.get('cursor')
          ? new Response(null, { status: 503 })
          : { items: [filing()], next_cursor: 'page-2' },
    })
    renderRoute('/')

    await userEvent.click(
      await screen.findByRole('button', { name: 'Load more' }),
    )
    expect(await screen.findByRole('alert')).toHaveTextContent(
      'The server had a problem',
    )
    expect(screen.getByRole('link', { name: /Kevan Parekh/ })).toBeVisible()
    expect(screen.getByRole('button', { name: 'Load more' })).toBeVisible()
  })

  it('explains API errors', async () => {
    mockApi({ '/filings': () => new Response(null, { status: 503 }) })
    renderRoute('/')
    expect(await screen.findByRole('alert')).toHaveTextContent(
      'The server had a problem',
    )
  })
})
