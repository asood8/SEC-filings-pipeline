import { Link } from 'react-router'
import { ExternalLink } from '../components/ExternalLink'
import { SITE_NAME } from '../lib/site'
import { usePageTitle } from '../lib/usePageTitle'
import styles from './AboutPage.module.css'

export function AboutPage() {
  usePageTitle('About')
  return (
    <article className={styles.page}>
      <h1>About {SITE_NAME}</h1>
      <p>
        This site follows new SEC filings from a{' '}
        <Link to="/companies">watchlist of large US companies</Link>: the
        Fortune 100 companies whose shares trade on a market, the next four
        hundred largest by revenue, and a few other widely followed names. It
        summarizes each filing in plain English, lets you{' '}
        <Link to="/search">search them</Link> by keyword or by meaning, and can{' '}
        <Link to="/alerts">alert you</Link> on Discord, Slack, or email when a
        company you follow files.
      </p>

      <h2>What it covers</h2>
      <ul>
        <li>
          <strong>Form 4</strong>: insider trades, where a company's officers,
          directors, and largest shareholders report buying, selling, or being
          given its shares.
        </li>
        <li>
          <strong>Form 8-K</strong>: current reports of major events, such as
          results, agreements, executive changes, and shareholder votes, with
          any press release attached.
        </li>
        <li>
          <strong>Amendments</strong> (4/A, 8-K/A): corrections, linked to the
          filing they amend. A corrected insider trade counts once, with the
          corrected figures.
        </li>
        <li>
          <strong>Earnings-call Q&amp;A</strong>: what analysts asked and
          management answered, for the companies that publish their call
          transcripts and allow automated downloads.
        </li>
      </ul>
      <p>
        Other forms, such as annual and quarterly reports, aren't collected yet.
        When a company joins the watchlist, its filings from the previous 30
        days are collected; older ones aren't. Missing a company? Signed-in
        visitors can <Link to="/suggest">suggest one</Link>.
      </p>

      <h2>Where the data comes from</h2>
      <p>
        Every filing comes from{' '}
        <ExternalLink href="https://www.sec.gov/edgar/search/">
          SEC EDGAR
        </ExternalLink>
        , the US Securities and Exchange Commission's public database of company
        filings. Each filing's page links to the original on sec.gov, which is
        always the authoritative version. This site isn't affiliated with or
        endorsed by the SEC.
      </p>
      <p>
        Earnings-call transcripts come from the companies' own investor sites,
        only where their terms allow automated downloads. Only summaries are
        shown here; each links to the full transcript on the company's site.
      </p>

      <h2>How fresh it is</h2>
      <p>
        The site checks EDGAR for new filings every 10 minutes. A Form 4's
        summary is ready seconds later; an 8-K's can take a few minutes. The
        first alert it sent, for an Apple Form 4 on 8 October 2026, reached
        Discord 8½ minutes after the SEC accepted the filing.
      </p>

      <h2>How summaries are written</h2>
      <p>
        Form 4 summaries are filled in from the filing's own data by a fixed
        template, so names, share counts, and prices appear as filed. Form 8-K
        summaries are written by a small AI language model, and can misstate or
        leave out facts. A check compares every number in an 8-K summary with
        the filing and lists any it can't find on the filing's page, but it
        can't catch every mistake. Earnings-call Q&amp;A is summarized the same
        way, one question at a time, and is checked against the transcript.
      </p>
      <p>
        The models: Meta&apos;s Llama 3.2 (3B), run on the site&apos;s own
        server, and Google&apos;s Gemini when that one is unavailable. Built
        with Llama.
      </p>

      <h2 id="unusual-filings">Unusual filings</h2>
      <p>
        A model of companies&apos; filing histories, built from twenty years of
        SEC filings by 16,800 companies, estimates how likely each kind of
        filing was at the moment it arrived. A filing is marked{' '}
        <strong>unusual</strong> when its kind and timing were rarer than almost
        all of the company&apos;s recent filings: the top 1% for 8-Ks, the top
        5% for Form 4s. Its page says why, for example &ldquo;at that moment the
        model expected about one every 10 years&rdquo;.
      </p>
      <p>
        It describes the filing&apos;s type and timing, not its content: an
        unusual filing isn&apos;t necessarily bad news, and a routine one can
        still matter. Companies with too little filing history to compare with
        get no score. Like everything here, it isn&apos;t investment advice.
      </p>

      <h2 id="what-follows">What comes after unusual filings</h2>
      <p>
        An unusual filing&apos;s page also says where filings like it tended to
        lead. For each kind of filing, it counts what large US companies filed
        in the 90 days after one, from 2006 to 2023, and compares that with how
        often such filings usually come. After an 8-K saying past financial
        statements can&apos;t be relied on, for example, a notice of a late
        report came in 24% of cases, against under 1% usually.
      </p>
      <p>
        Only clear differences are listed: at least twice the usual odds (or
        half), more than the same companies&apos; own habits explain, and found
        in two separate periods. Often nothing stands out. That is the case for
        insider gifts and awards, and the page says so. In lists, ▲ marks the
        filings of a kind that some other filing followed in at least 10% of
        cases, and the <Link to="/?unusual=1&followed=1">latest filings</Link>{' '}
        can be kept to those. An 8-K that reports a bankruptcy, a change in
        control, or a delisting notice is counted as that, whatever else it
        reports. A company counts as large for three years after a kind of
        registration open only to companies with about $700 million or more of
        stock in public hands.
      </p>
      <p>
        These are counts of past filings by many companies, not a forecast for
        the one that filed, and not a cause: an 8-K about an employee
        plan&apos;s trading pause doesn&apos;t bring a merger about, but mergers
        often bring such a pause. They never say whether a stock will rise or
        fall.
      </p>

      <h2 id="forecasts">Forecasts of rare filings</h2>
      <p>
        The same model also looks ahead. Each night it plays out many possible
        next 90 days for each company, from its filings so far, and counts how
        often a rare kind of filing comes up: a notice that a report will be
        late, an 8-K saying past financial statements can&apos;t be relied on, a
        change of auditor, a notice ending a stock&apos;s listing. The chances
        are then adjusted to how often such filings really followed in earlier
        years.
      </p>
      <p>
        A company page shows them only for kinds of filing whose forecasts
        passed a check on years the model never saw: enough cases, better than
        counting the industry&apos;s past filings, close to the number that
        really came, and able to tell likelier companies from less likely ones.
        Each chance stands beside how often such a filing came for all companies
        and for companies in the same industry group, and beside how the check
        went for that kind of filing. The likeliest come first. Chances under 1%
        are shown as &ldquo;under 1%&rdquo;, and are folded away until asked
        for.
      </p>
      <p>
        ▲ and ▼ mark a chance that rose or fell clearly since about a month
        before: by at least one percentage point and half its odds (from 3% to
        5%, say), and by more than the simulation&apos;s own noise. Some chances
        rise and fall with the season for every company: notices of late annual
        reports come when the reports are due, and shareholders write before
        annual meetings. When a chance moved about as much as other
        companies&apos; did, the page says so instead of showing an arrow. Up or
        down isn&apos;t good or bad news by itself.
      </p>
      <p>
        A forecast describes filings, not what a company does or will do. A
        chance of 5% means that 95 of every 100 timelines like it were followed
        by no such filing. Forecasts are never sent as alerts, and companies
        aren&apos;t ranked by them. They aren&apos;t investment advice.
      </p>

      <h2>Limits</h2>
      <ul>
        <li>
          Summaries are generated automatically and may contain errors. Read the
          original filing before relying on one.
        </li>
        <li>
          Nothing on this site is investment advice. See the{' '}
          <Link to="/terms">terms</Link> and the{' '}
          <Link to="/privacy">privacy</Link> page.
        </li>
        <li>
          &ldquo;Fortune 100&rdquo; refers to Fortune&apos;s published list;
          this site has no connection to Fortune or to any company it covers.
        </li>
      </ul>
    </article>
  )
}
