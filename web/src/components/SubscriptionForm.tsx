import { useQuery } from '@tanstack/react-query'
import { type FormEvent, useRef, useState } from 'react'
import { Link } from 'react-router'
import {
  type AlertPreviewParams,
  alertPreviewQuery,
  useCreateSubscriptions,
} from '../api/account'
import type { Destination, Subscription, User } from '../api/client'
import { watchlistQuery } from '../api/queries'
import { readForm4Filters, readForm8KItems } from '../lib/alertFilters'
import { formatDate, formLabel } from '../lib/format'
import { Form4FilterFields, Form8KItemFields } from './AlertFilters'
import { ErrorMessage } from './QueryStatus'
import { Section } from './Section'
import styles from './Subscriptions.module.css'

type Webhook = 'discord' | 'slack'

const WEBHOOKS: { channel: Webhook; label: string; placeholder: string }[] = [
  {
    channel: 'discord',
    label: 'Discord',
    placeholder: 'https://discord.com/api/webhooks/…',
  },
  {
    channel: 'slack',
    label: 'Slack',
    placeholder: 'https://hooks.slack.com/services/…',
  },
]

const NEW_WEBHOOK = 'new'
const PREVIEW_DAYS = 90

/** One entry per webhook already in use: its masked URL and a subscription to copy it from. */
function savedWebhooks(subscriptions: Subscription[], channel: Webhook) {
  const byTarget = new Map<string, number>()
  for (const s of subscriptions) {
    if (s.channel === channel && !byTarget.has(s.target))
      byTarget.set(s.target, s.id)
  }
  return [...byTarget].map(([target, id]) => ({ target, id }))
}

type Props = {
  user: User
  subscriptions: Subscription[]
  initialTicker?: string
}

export function SubscriptionForm({
  user,
  subscriptions,
  initialTicker,
}: Props) {
  const companies = useQuery(watchlistQuery())
  const create = useCreateSubscriptions()
  const [chosenTickers, setTickers] = useState<string[]>(
    initialTicker ? [initialTicker.toUpperCase().replaceAll('.', '-')] : [],
  )
  const [filter, setFilter] = useState('')
  const [query, setQuery] = useState('')
  const [unusualOnly, setUnusualOnly] = useState(false)
  const [channels, setChannels] = useState({
    discord: false,
    slack: false,
    email: false,
  })
  const [result, setResult] = useState<string>()
  const formRef = useRef<HTMLFormElement>(null)
  // The settings last previewed; any change to the form clears the preview.
  const [previewed, setPreviewed] = useState<AlertPreviewParams>()
  const preview = useQuery({
    ...alertPreviewQuery(previewed ?? {}),
    enabled: previewed !== undefined,
  })

  // A link here can name a company that isn't on the watchlist (?ticker=...). It would have no
  // checkbox to take it away with, so it isn't selected.
  const tickers = companies.data
    ? chosenTickers.filter((t) =>
        companies.data.items.some((c) => c.ticker === t),
      )
    : chosenTickers
  const needle = filter.trim().toLowerCase()
  const shown = (companies.data?.items ?? []).filter(
    (c) =>
      tickers.includes(c.ticker) ||
      c.ticker.toLowerCase().includes(needle) ||
      c.name.toLowerCase().includes(needle),
  )
  const destinations = Object.values(channels).filter(Boolean).length
  const words = query.trim()
  // With words or unusual filings only, and no companies: one alert on every company per
  // destination.
  const total =
    (tickers.length || (words || unusualOnly ? 1 : 0)) * destinations

  function toggleTicker(ticker: string) {
    setTickers((current) =>
      current.includes(ticker)
        ? current.filter((t) => t !== ticker)
        : [...current, ticker],
    )
  }

  function showPreview() {
    const data = new FormData(formRef.current!)
    const { form4_trades, form4_min_value } = readForm4Filters(data)
    setPreviewed({
      tickers,
      query: words || undefined,
      form_types: data.getAll('form') as SubscriptionBatchForms,
      form4_trades,
      form4_min_value: form4_min_value ?? undefined,
      form8k_items: readForm8KItems(data),
      unusual_only: unusualOnly,
      days: PREVIEW_DAYS,
    })
  }

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    const form = event.currentTarget
    const data = new FormData(form)
    const chosen: Destination[] = []
    for (const { channel } of WEBHOOKS) {
      if (!channels[channel]) continue
      const saved = data.get(`${channel}-saved`)?.toString()
      chosen.push(
        saved && saved !== NEW_WEBHOOK
          ? { channel, target_from: Number(saved) }
          : { channel, target: String(data.get(`${channel}-url`)).trim() },
      )
    }
    if (channels.email) chosen.push({ channel: 'email' })
    setResult(undefined)
    create.mutate(
      {
        tickers,
        query: words || null,
        form_types: data.getAll('form') as SubscriptionBatchForms,
        ...readForm4Filters(data),
        form8k_items: readForm8KItems(data),
        unusual_only: unusualOnly,
        destinations: chosen,
      },
      {
        onSuccess: ({ created, existing }) => {
          const added = `Added ${created.length} alert${created.length === 1 ? '' : 's'}.`
          setResult(
            existing.length
              ? `${added} ${existing.length} already existed.`
              : added,
          )
          form.reset()
          setTickers([])
          setQuery('')
          setUnusualOnly(false)
          setChannels({ discord: false, slack: false, email: false })
        },
      },
    )
  }

  return (
    <Section title="Add alerts" id="add-alerts">
      <form
        ref={formRef}
        aria-labelledby="add-alerts"
        className={styles.form}
        onSubmit={submit}
        onChange={() => setPreviewed(undefined)}
      >
        <fieldset>
          <legend>
            Companies <span className="muted">({tickers.length} selected)</span>
          </legend>
          <input
            type="search"
            placeholder="Filter by name or ticker"
            aria-label="Filter companies"
            value={filter}
            onChange={(event) => setFilter(event.target.value)}
          />
          {tickers.length < chosenTickers.length && (
            <p className="muted">
              The company in this link isn&apos;t on the watchlist.{' '}
              <Link to="/suggest">Suggest a company</Link>
            </p>
          )}
          <div className={styles.companies}>
            {shown.map((company) => (
              <label key={company.cik} className={styles.chip}>
                <input
                  type="checkbox"
                  checked={tickers.includes(company.ticker)}
                  onChange={() => toggleTicker(company.ticker)}
                />
                <span className={styles.ticker}>{company.ticker}</span>
                <span className="muted">{company.name}</span>
              </label>
            ))}
          </div>
        </fieldset>

        <label>
          Only filings mentioning (optional)
          <input
            type="search"
            name="query"
            maxLength={100}
            placeholder='buyback, "credit facility", resign OR retire'
            value={query}
            onChange={(event) => setQuery(event.target.value)}
          />
        </label>
        <span className={styles.help}>
          A keyword alert: only filings whose summary matches, with the
          search&apos;s syntax. With no company chosen, any watchlist
          company&apos;s.
        </span>

        <label className={styles.inline}>
          <input
            type="checkbox"
            checked={unusualOnly}
            onChange={(event) => setUnusualOnly(event.target.checked)}
          />
          Only unusual filings
        </label>
        <span className={styles.help}>
          Only the filings the site marks unusual for their company (
          <Link to="/about#unusual-filings">what counts</Link>), and no earnings
          call Q&amp;A. With no company chosen, any watchlist company&apos;s.
        </span>

        <fieldset>
          <legend>Forms (none checked means all)</legend>
          <label className={styles.inline}>
            <input type="checkbox" name="form" value="4" /> Insider trades (Form
            4)
          </label>
          <label className={styles.inline}>
            <input type="checkbox" name="form" value="8-K" /> Current reports
            (8-K)
          </label>
          <label className={styles.inline}>
            <input type="checkbox" name="form" value="earnings-call" /> Earnings
            call Q&amp;A
          </label>
          <span className={styles.help}>
            Earnings call Q&amp;A: a summary of what analysts asked, after the
            call, for the companies that publish their transcripts.
          </span>
        </fieldset>

        <fieldset>
          <legend>Which insider trades</legend>
          <Form4FilterFields />
        </fieldset>

        <Form8KItemFields />

        <div>
          <button
            type="button"
            onClick={showPreview}
            disabled={!(tickers.length || words || unusualOnly)}
          >
            Preview the last {PREVIEW_DAYS} days
          </button>{' '}
          <span className={styles.help}>
            Which recent filings and earnings calls these settings would have
            sent.
          </span>
        </div>
        {previewed && preview.isError && <ErrorMessage error={preview.error} />}
        {/* Always in the page, so screen readers announce the preview when it appears. */}
        <div role="status">
          {previewed && preview.data && (
            <p>
              {preview.data.matched === 0
                ? `No filings in the last ${PREVIEW_DAYS} days would have sent this alert.`
                : `${preview.data.matched}${preview.data.capped ? '+' : ''} filing${preview.data.matched === 1 ? '' : 's'} in the last ${PREVIEW_DAYS} days would have sent this alert${preview.data.matched > preview.data.items.length ? `; the newest ${preview.data.items.length}:` : ':'}`}
            </p>
          )}
        </div>
        {previewed && preview.data && preview.data.items.length > 0 && (
          <ul className={styles.preview}>
            {preview.data.items.map((f) => (
              <li key={f.accession_no}>
                <Link to={`/filings/${f.accession_no}`}>
                  {f.ticker} {formLabel(f.form_type)}:{' '}
                  {f.headline ?? 'summary pending'}
                </Link>{' '}
                <span className="muted">{formatDate(f.filed_at)}</span>
              </li>
            ))}
          </ul>
        )}
        {previewed && preview.data && preview.data.calls.length > 0 && (
          <>
            <p>
              {callsSentence(
                preview.data.calls_matched,
                preview.data.calls.length,
                preview.data.matched > 0,
              )}
            </p>
            <ul className={styles.preview}>
              {preview.data.calls.map((call) => (
                <li key={call.id}>
                  <Link to={`/calls/qa/${call.id}`}>
                    {call.ticker} earnings call Q&amp;A: {call.headline}
                  </Link>{' '}
                  <span className="muted">{formatDate(call.call_date)}</span>
                </li>
              ))}
            </ul>
          </>
        )}

        <fieldset>
          <legend>Send to (one or more)</legend>
          {WEBHOOKS.map(({ channel, label, placeholder }) => (
            <WebhookDestination
              key={channel}
              channel={channel}
              label={label}
              placeholder={placeholder}
              checked={channels[channel]}
              onToggle={(on) => setChannels((c) => ({ ...c, [channel]: on }))}
              saved={savedWebhooks(subscriptions, channel)}
            />
          ))}
          {/* Off until the site has a mail sender (API_EMAIL_ALERTS). */}
          {user.email_alerts && (
            <label className={styles.inline}>
              <input
                type="checkbox"
                checked={channels.email}
                onChange={(event) =>
                  setChannels((c) => ({ ...c, email: event.target.checked }))
                }
              />
              Email to {user.email}
            </label>
          )}
        </fieldset>

        {create.isError && <ErrorMessage error={create.error} />}
        {/* Always in the page, so screen readers announce the result when it appears. */}
        <div role="status">{result && <p className="muted">{result}</p>}</div>
        <p>
          <button type="submit" disabled={total === 0 || create.isPending}>
            {create.isPending
              ? 'Saving…'
              : total === 0
                ? 'Choose what to follow, and where to send'
                : `Add ${total} alert${total === 1 ? '' : 's'}`}
          </button>
        </p>
      </form>
    </Section>
  )
}

type SubscriptionBatchForms = ('4' | '8-K' | 'earnings-call')[]

/** "1 earnings call's Q&A ... would have sent this alert:" ("2 earnings calls'"; "it too" after
 * matching filings), for the preview. */
function callsSentence(
  matched: number,
  shown: number,
  andFilings: boolean,
): string {
  const calls =
    matched === 1 ? "1 earnings call's" : `${matched} earnings calls'`
  const newest = matched > shown ? `; the newest ${shown}:` : ':'
  const sent = andFilings ? 'it too' : 'this alert'
  return `${calls} Q&A in the last ${PREVIEW_DAYS} days would have sent ${sent}${newest}`
}

type WebhookProps = {
  channel: Webhook
  label: string
  placeholder: string
  checked: boolean
  onToggle: (checked: boolean) => void
  saved: { target: string; id: number }[]
}

function WebhookDestination({
  channel,
  label,
  placeholder,
  checked,
  onToggle,
  saved,
}: WebhookProps) {
  const [choice, setChoice] = useState(saved[0]?.id.toString() ?? NEW_WEBHOOK)
  const pasting = saved.length === 0 || choice === NEW_WEBHOOK
  return (
    <div className={styles.destination}>
      <label className={styles.inline}>
        <input
          type="checkbox"
          checked={checked}
          onChange={(event) => onToggle(event.target.checked)}
        />
        {label}
      </label>
      {checked && (
        <div className={styles.webhook}>
          {saved.length > 0 && (
            <label>
              <span className="visually-hidden">{label} webhook</span>
              <select
                name={`${channel}-saved`}
                value={choice}
                onChange={(event) => setChoice(event.target.value)}
              >
                {saved.map(({ target, id }) => (
                  <option key={id} value={id}>
                    Same webhook as before ({target.slice(-5)})
                  </option>
                ))}
                <option value={NEW_WEBHOOK}>A new webhook URL…</option>
              </select>
            </label>
          )}
          {pasting && (
            <label>
              <span className="visually-hidden">{label} webhook URL</span>
              <input
                name={`${channel}-url`}
                type="url"
                required
                placeholder={placeholder}
                autoComplete="off"
              />
            </label>
          )}
        </div>
      )}
    </div>
  )
}
