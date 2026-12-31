import { useQuery } from '@tanstack/react-query'
import { useRef } from 'react'
import { Link, useSearchParams } from 'react-router'
import {
  meQuery,
  subscriptionsQuery,
  useDeleteAccount,
  useSignOut,
} from '../api/account'
import type { User } from '../api/client'
import { ErrorMessage, Loading } from '../components/QueryStatus'
import { Section } from '../components/Section'
import { SignInPrompt } from '../components/SignInPrompt'
import { SubscriptionForm } from '../components/SubscriptionForm'
import { SubscriptionList } from '../components/SubscriptionList'
import { loadGoogleSignIn } from '../lib/googleSignIn'
import { useFocusWhenSignedInOrOut } from '../lib/useFocusWhenSignedInOrOut'
import { usePageTitle } from '../lib/usePageTitle'
import styles from './AlertsPage.module.css'

export function AlertsPage() {
  const me = useQuery(meQuery())
  const heading = useRef<HTMLHeadingElement>(null)
  useFocusWhenSignedInOrOut(me.data, heading)
  usePageTitle('Alerts')

  return (
    <>
      <h1 ref={heading} tabIndex={-1}>
        Alerts
      </h1>
      <p className="lede">
        Get a Discord, Slack, or email message when a company you follow files a
        Form 4 or an 8-K, with its plain-English summary. One message per
        filing, never repeats.
      </p>
      {me.isPending ? (
        <Loading />
      ) : me.isError ? (
        <ErrorMessage error={me.error} />
      ) : me.data ? (
        <SignedIn user={me.data} />
      ) : (
        <SignedOut />
      )}
    </>
  )
}

function SignedOut() {
  return (
    <div className={styles.parts}>
      <Section title="Set up alerts">
        <SignInPrompt>
          Sign in with your Google account to set up alerts.
        </SignInPrompt>
      </Section>
      <Section title="What you can follow">
        <dl className={styles.choices}>
          <dt>Companies</dt>
          <dd>One or many, for every filing or only some kinds.</dd>
          <dt>Insider trades</dt>
          <dd>
            Only open-market trades, or only purchases, from an amount you
            choose.
          </dd>
          <dt>8-K items</dt>
          <dd>Such as officer changes, acquisitions, or auditor changes.</dd>
          <dt>Words</dt>
          <dd>A phrase in any company&apos;s filings.</dd>
          <dt>Unusual filings</dt>
          <dd>
            Only what breaks a company&apos;s pattern.{' '}
            <Link to="/about#unusual-filings">What counts as unusual?</Link>
          </dd>
        </dl>
      </Section>
    </div>
  )
}

function SignedIn({ user }: { user: User }) {
  const [params] = useSearchParams()
  const subscriptions = useQuery(subscriptionsQuery())
  const signOut = useSignOut()
  const deleteAccount = useDeleteAccount()
  const alertsHeading = useRef<HTMLHeadingElement>(null)

  function leave() {
    // Stop Google from signing this browser straight back in.
    loadGoogleSignIn().then(
      (google) => google.accounts.id.disableAutoSelect(),
      () => {},
    )
    signOut.mutate()
  }

  function deleteForGood() {
    if (
      window.confirm(
        "Delete your account and all your alerts? This can't be undone.",
      )
    )
      deleteAccount.mutate()
  }

  return (
    <div className={styles.parts}>
      <Section title="Your alerts" headingRef={alertsHeading}>
        {subscriptions.isPending ? (
          <Loading />
        ) : subscriptions.isError ? (
          <ErrorMessage error={subscriptions.error} />
        ) : (
          <SubscriptionList
            subscriptions={subscriptions.data}
            onRemoved={() => alertsHeading.current?.focus()}
          />
        )}
      </Section>
      {subscriptions.data && (
        <SubscriptionForm
          user={user}
          subscriptions={subscriptions.data}
          initialTicker={params.get('ticker') ?? undefined}
        />
      )}
      <Section title="Your account">
        <p>
          Signed in as <strong>{user.email}</strong>.{' '}
          <button type="button" onClick={leave} disabled={signOut.isPending}>
            Sign out
          </button>
        </p>
        {signOut.isError && <ErrorMessage error={signOut.error} />}
        <details>
          <summary>Delete your account</summary>
          <p>This removes your account, every alert, and your alert history.</p>
          <button
            type="button"
            onClick={deleteForGood}
            disabled={deleteAccount.isPending}
          >
            Delete my account
          </button>
          {deleteAccount.isError && (
            <ErrorMessage error={deleteAccount.error} />
          )}
        </details>
      </Section>
    </div>
  )
}
