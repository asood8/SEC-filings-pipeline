import { type FormEvent, type KeyboardEvent, useRef, useState } from 'react'
import { Link } from 'react-router'
import { useDeleteSubscription, useUpdateSubscription } from '../api/account'
import type { Subscription } from '../api/client'
import { formatDateTime, formLabel } from '../lib/format'
import { ErrorMessage } from './QueryStatus'
import styles from './Subscriptions.module.css'
import {
  form4FilterLabel,
  form8kItemsLabel,
  readForm4Filters,
  readForm8KItems,
} from '../lib/alertFilters'
import { Form4FilterFields, Form8KItemFields } from './AlertFilters'

const CHANNEL_NAMES = { discord: 'Discord', slack: 'Slack', email: 'Email' }

/** Subscriptions grouped by company, in the order they were first added; keyword alerts on
 * every company form a group of their own. */
function byCompany(subscriptions: Subscription[]) {
  const groups = new Map<number | 'any', Subscription[]>()
  for (const s of subscriptions) {
    const key = s.company?.cik ?? 'any'
    groups.set(key, [...(groups.get(key) ?? []), s])
  }
  return [...groups.values()]
}

/** "“buyback”" for a keyword alert, for labels and the list. */
function quoted(query: string) {
  return `\u201c${query}\u201d`
}

function formsLabel(forms: string[]) {
  return forms.length === 0
    ? 'all forms'
    : forms
        .map((form) =>
          form === 'earnings-call' ? 'earnings call Q&A' : formLabel(form),
        )
        .join(' and ')
}

type Props = {
  subscriptions: Subscription[]
  /** Called once an alert is gone, to put focus somewhere sensible: its button went with it. */
  onRemoved?: () => void
}

export function SubscriptionList({ subscriptions, onRemoved }: Props) {
  const remove = useDeleteSubscription()
  const [removed, setRemoved] = useState<string>()

  function removeOne(id: number, label: string) {
    if (remove.isPending) return
    setRemoved(undefined)
    remove.mutate(id, {
      onSuccess: () => {
        setRemoved(`Removed the ${label}.`)
        onRemoved?.()
      },
    })
  }

  return (
    <>
      {/* Always in the page, so screen readers announce a removal. */}
      <div role="status">{removed && <p className="muted">{removed}</p>}</div>
      {remove.isError && <ErrorMessage error={remove.error} />}
      {subscriptions.length === 0 ? (
        <p className="muted">No alerts yet. Add some below.</p>
      ) : (
        <Groups
          subscriptions={subscriptions}
          onRemove={removeOne}
          removing={remove.isPending}
        />
      )}
    </>
  )
}

function Groups({
  subscriptions,
  onRemove,
  removing,
}: {
  subscriptions: Subscription[]
  onRemove: (id: number, label: string) => void
  removing: boolean
}) {
  return (
    <>
      <p className={styles.used}>{subscriptions.length} of 25 alerts used.</p>
      <ul className={styles.list}>
        {byCompany(subscriptions).map((group) => {
          const { company } = group[0]
          return (
            <li key={company?.cik ?? 'any'} className={styles.item}>
              <div>
                {company ? (
                  <>
                    <Link
                      to={`/companies/${company.ticker}`}
                      className={styles.ticker}
                    >
                      {company.ticker}
                    </Link>{' '}
                    {company.name}
                  </>
                ) : (
                  <strong>Any watchlist company</strong>
                )}
              </div>
              <ul className={styles.destinations}>
                {group.map((subscription) => (
                  <Destination
                    key={subscription.id}
                    subscription={subscription}
                    onRemove={(label) => onRemove(subscription.id, label)}
                    removing={removing}
                  />
                ))}
              </ul>
            </li>
          )
        })}
      </ul>
    </>
  )
}

type DestinationProps = {
  subscription: Subscription
  onRemove: (label: string) => void
  removing: boolean
}

function Destination({ subscription, onRemove, removing }: DestinationProps) {
  const [editing, setEditing] = useState(false)
  const editButton = useRef<HTMLButtonElement>(null)
  const update = useUpdateSubscription()
  const channel = CHANNEL_NAMES[subscription.channel]
  const subject = [
    subscription.company?.ticker,
    subscription.query && quoted(subscription.query),
    subscription.unusual_only && 'unusual filings',
  ]
    .filter(Boolean)
    .join(' ')
  const label = `${subject} ${channel} alert`
  // An alert on every company with no words is only about unusual filings: that stays.
  const unusualFixed = subscription.company === null && !subscription.query
  const filters = [
    form4FilterLabel(subscription),
    form8kItemsLabel(subscription),
  ]
    .filter(Boolean)
    .join(' · ')

  /** Closes the edit form, putting focus back on the button that opened it. */
  function close() {
    setEditing(false)
    editButton.current?.focus()
  }

  function save(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    const data = new FormData(event.currentTarget)
    const forms = data.getAll('form') as ('4' | '8-K' | 'earnings-call')[]
    update.mutate(
      {
        id: subscription.id,
        form_types: forms,
        ...readForm4Filters(data),
        form8k_items: readForm8KItems(data),
        ...(unusualFixed ? {} : { unusual_only: data.has('unusual') }),
      },
      { onSuccess: close },
    )
  }

  function closeOnEscape(event: KeyboardEvent<HTMLFormElement>) {
    if (event.key !== 'Escape') return
    event.preventDefault()
    close()
  }

  return (
    <li className={styles.destination}>
      <div className={styles.row}>
        <span>
          {channel} <span className={styles.target}>{subscription.target}</span>{' '}
          {subscription.query && (
            <span>mentioning {quoted(subscription.query)}</span>
          )}{' '}
          {subscription.unusual_only && <span>unusual filings only</span>}{' '}
          <span className="muted">({formsLabel(subscription.form_types)})</span>
          {filters && <span className="muted"> · {filters}</span>}
        </span>
        <span className={styles.actions}>
          <button
            ref={editButton}
            type="button"
            onClick={() => setEditing(!editing)}
            aria-expanded={editing}
            aria-label={`Edit the forms and filters for the ${label}`}
          >
            Edit
          </button>
          <button
            type="button"
            onClick={() => onRemove(label)}
            aria-disabled={removing || undefined}
            aria-label={`Remove the ${label}`}
          >
            Remove
          </button>
        </span>
      </div>
      <LastDelivery subscription={subscription} />
      {editing && (
        <form
          className={styles.edit}
          onSubmit={save}
          onKeyDown={closeOnEscape}
          aria-label={`Forms for the ${label}`}
        >
          <label className={styles.inline}>
            <input
              type="checkbox"
              name="form"
              value="4"
              defaultChecked={subscription.form_types.includes('4')}
            />{' '}
            Form 4
          </label>
          <label className={styles.inline}>
            <input
              type="checkbox"
              name="form"
              value="8-K"
              defaultChecked={subscription.form_types.includes('8-K')}
            />{' '}
            8-K
          </label>
          <label className={styles.inline}>
            <input
              type="checkbox"
              name="form"
              value="earnings-call"
              defaultChecked={subscription.form_types.includes('earnings-call')}
            />{' '}
            Earnings call Q&amp;A
          </label>
          <span className="muted">None checked means all forms.</span>
          <Form4FilterFields
            trades={subscription.form4_trades}
            minValue={subscription.form4_min_value}
          />
          <Form8KItemFields items={subscription.form8k_items} />
          {!unusualFixed && (
            <label className={styles.inline}>
              <input
                type="checkbox"
                name="unusual"
                defaultChecked={subscription.unusual_only}
              />{' '}
              Only unusual filings
            </label>
          )}
          <button type="submit" disabled={update.isPending}>
            {update.isPending ? 'Saving…' : 'Save'}
          </button>
          {update.isError && <ErrorMessage error={update.error} />}
        </form>
      )}
    </li>
  )
}

function LastDelivery({ subscription }: { subscription: Subscription }) {
  const last = subscription.last_delivery
  if (!last) return <p className={styles.status}>No alerts yet.</p>
  const when = formatDateTime(last.at)
  const ticker = subscription.company ? `${subscription.company.ticker} ` : ''
  const filing =
    last.call_id != null ? (
      <Link to={`/calls/qa/${last.call_id}`}>
        {when}{' '}
        <span className="visually-hidden">
          (the {ticker}earnings call Q&amp;A alerted)
        </span>
      </Link>
    ) : (
      <Link to={`/filings/${last.accession_no}`}>
        {when}{' '}
        <span className="visually-hidden">(the {ticker}filing alerted)</span>
      </Link>
    )
  if (last.status === 'sent') {
    return <p className={styles.status}>Last alert sent {filing}.</p>
  }
  if (last.status === 'pending') {
    return (
      <p className={styles.status}>
        Last alert ({filing}) hasn't gone through yet
        {last.error ? `: ${last.error}` : ''}. We keep trying for three days.
      </p>
    )
  }
  return (
    <p className={`${styles.status} ${styles.failed}`} role="status">
      Last alert failed ({filing}): {last.error ?? 'rejected'}.
      {subscription.channel !== 'email' &&
        ' If the webhook was deleted, remove this alert and add it again with a new one.'}
    </p>
  )
}
