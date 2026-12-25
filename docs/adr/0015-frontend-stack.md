# ADR-0015: Frontend stack: Vite, React, and TypeScript

- **Status:** Accepted
- **Date:** 2026-10-06

## Context

Phase 5 adds the website: the latest filings, search, company pages, filing detail (summary plus
a link to the original on sec.gov), and subscription management. The brief puts it on Cloudflare
Pages as static files, which is free, and leaves the framework open: Next.js or something lighter.

What shapes the choice:

- **Every page is driven by live API data.** New filings arrive all day, so filing and company
  pages can't be generated ahead of time. They are rendered in the browser from API calls either
  way.
- **No server.** Static hosting means no server-side rendering and no API routes in the frontend.
  The FastAPI service is the only backend.
- **The API already defines the contract** as an OpenAPI schema, and it will keep changing as
  phases add endpoints.
- **Every component must earn its place**, and the site is small: about six pages.

## Decision

We will build the website as a single-page app with **Vite, React, and TypeScript** (strict) in
`web/`, deployed to Cloudflare Pages as static files. The user chose this on 2026-10-06.

- **Routing:** React Router. Anything worth sharing lives in the URL (feed filter, search terms,
  search mode), so every view has a link. `public/_redirects` tells Pages to serve `index.html`
  for every path, so deep links work.
- **Server data:** TanStack Query handles caching, loading and error states, retries (network and
  5xx errors only, never 4xx or 429), and cursor pagination ("Load more").
- **Typed API client:** TypeScript types are generated from the API's OpenAPI schema
  (openapi-typescript), and requests go through a typed client (openapi-fetch). An API change that
  breaks the website becomes a compile error. CI regenerates the types and fails if the committed
  copy is stale (`make web-types`).
- **Styling:** plain CSS, with CSS modules for component styles and CSS variables for a light and
  a dark theme. No UI framework or utility-CSS tool.
- **Quality:** Vitest and Testing Library render whole pages against a stubbed `fetch`. oxlint
  lints and Prettier formats. CI runs lint, type-check, tests, and a production build in its own
  job.
- **Runtime:** Node.js 24 LTS (`web/.nvmrc`), used only to build. Production serves plain files.

### Accessibility, page titles, and the About page (added 2026-10-09)

- **Accessibility target: WCAG 2.2 AA**, checked from the code and with DOM tests (no browser
  was available to test with). A single-page app has to do what a full page load does for free:
  after following a link, focus moves to the new page's heading so a screen reader announces it,
  and a skip link leads past the header. Tables keep explicit ARIA roles, so the card layout on
  a phone is still read as a table. A test reads `index.css` and checks the contrast of every
  text and control colour pair in both themes, so a colour change can't quietly drop below AA.
- **Page titles:** a `usePageTitle` hook sets `document.title` ("Apple Inc. (AAPL) · SEC
  Filings") rather than React 19's `<title>` element, which React removes when its page
  unmounts, so the tab showed the bare URL while the next page loaded.
- **About page** (`/about`, linked from every page's footer): what the site covers, that the
  data comes from SEC EDGAR and the site isn't affiliated with the SEC, how fresh it is (EDGAR
  is checked every 10 minutes; the first real alert arrived 8½ minutes after acceptance), how
  summaries are written, and their limits (automated, may contain errors, not investment
  advice). Its facts come from the configuration and the README, so it needs updating when
  those change: the polling interval, the form types, or the 30-day lookback.
- **Privacy and terms pages** (`/privacy`, `/terms`, in the footer; added 2026-11-11, before the
  public launch). Privacy says what is kept and why (the Google email and identifier, alerts
  and their destinations, alert history, suggestions, sessions; IP addresses in logs for up to
  14 days), which services process it, that there are no ads, analytics or tracking, and how to
  delete it all. It describes what the code does (ADR-0012, ADR-0013, ADR-0016), so it changes
  when that does. Google needs its address to let anyone sign in (the OAuth consent screen's
  "In production"). Terms: not investment advice, summaries can be wrong, no warranty, fair use.
  The contact address is on the site's own domain, forwarded by Cloudflare Email Routing, so no
  personal address is published. The About page names the models and says "Built with Llama",
  as the Llama 3.2 license asks of a service that uses it. Written without a lawyer.

### Page design (added 2026-12-24)

Every headline was bold and blue, so an $8.2 billion acquisition looked like a routine stock
credit, lines ran to 130 characters, and feed addresses and method notes came before the content.
The pages now share one layout and a few rules:

- **Two columns** (`components/Section`): a narrow one that names things (a day, a part of a
  filing, a letter) beside the content, which keeps to about 70 characters a line. One column on
  a phone.
- **Weight marks news:** 8-Ks and unusual filings are semibold, routine Form 4s regular. Headlines
  are in the text's color; the accent is for links, tickers and controls, and "Unusual" is the
  only colored label.
- **Shares as bars** (`components/ShareBar`): one color, a line where the usual share is, and
  always the figure beside it, so the bar itself is hidden from screen readers.
- **Public Sans** (`@fontsource-variable/public-sans`, SIL Open Font License), served from the
  site, so the CSP's `font-src 'self'` holds and no visitor's address goes to a font host. English
  pages load one 27 KB file.

The contrast ratios were computed again for both color schemes: at least 4.5:1 for text and 3:1
for the outlines of controls.

## Alternatives considered

- **Next.js with static export.** Its main strengths are server-side rendering, server
  components, and API routes, and a static export uses none of them. Dynamic routes in an export
  must be listed at build time, which doesn't work for filings that arrive after the build, so
  filing pages would need workarounds. It's more recognizable on a CV, but it doesn't earn its
  extra complexity here.
- **Astro.** Excellent for content sites, but this site's content is live API data, so most pages
  would be client-side islands anyway.
- **SvelteKit.** Comparable fit, smaller ecosystem; React is the more transferable skill.
- **Fetching with `useEffect` instead of TanStack Query.** That means rewriting caching, retries,
  deduplication, and pagination state by hand.
- **Hand-written API types.** They drift from the API silently. Generated types can't.
- **Tailwind or a component library.** Another tool and build step for a handful of pages. Plain
  CSS with variables covers it.

## Consequences

- **Small and fast to build:** the production bundle is about 116 KB gzipped, and builds take
  under a second.
- **Limited SEO:** pages render in the browser, so search engines see less content than with
  server rendering. That's acceptable for this project. A static "latest filings" snapshot could
  be generated at build time later if it ever matters.
- **Version pins to watch:** openapi-typescript 7 declares support for TypeScript 5 only. An npm
  `overrides` entry lets it use the project's TypeScript 6, and type generation works. Remove the
  override once it supports 6 or later. TypeScript 7 (the native compiler) is out, but the Vite
  template still pins 6.0. Upgrade once the tooling supports it.
- **Sign-in on the website:** Google's sign-in button loads a script from `accounts.google.com`
  on the account page. The session itself is the API's HttpOnly cookie (ADR-0013), so the
  website never handles tokens.
- **Security headers:** the build writes Cloudflare Pages' `_headers` file
  (`web/src/lib/securityHeaders.ts`): nosniff, no framing, a referrer policy, a Permissions-Policy,
  a Cross-Origin-Opener-Policy that lets Google's sign-in popup report back, and a
  Content-Security-Policy allowing only the site, the API, and Google's sign-in. (The API sends
  its own; ADR-0011.) The policy
  ships report-only, since Google's sign-in can only be checked against it on the live site; once
  the browser console shows no violations there, rename the header to enforce it (runbook).
  - Checked 2026-11-14 on the live site (headless Chrome, every page signed out): Google's
    sign-in script adds its button's CSS as an inline `<style>`, which the policy refused; with
    the policy enforced the button rendered as a page-sized logo. `style-src` now allows inline
    styles (`'unsafe-inline'`): a hash would break whenever Google changes that CSS, and inline
    styles can't run code, while scripts stay limited to the site and Google's sign-in.
  - Enforced 2026-11-18: under the report-only header, every page of the live site (17, signed
    out, headless Chrome) reported only Cloudflare's Web Analytics beacon, which the zone adds
    and the Privacy page rules out; enforcing the policy blocks it. Signed-in pages add nothing
    but API calls (no profile pictures; webhook addresses are only form hints). The site also
    sends `Strict-Transport-Security` (two years; .app is HSTS-preloaded anyway).
- **Local development:** `make web` serves the site on port 3000, the origin the API's CORS
  settings and the Google OAuth client allow.

## Tools in plain language

- **Vite:** a development server that reloads the page instantly as code changes, and a bundler
  that turns the source into a few optimized static files for production.
- **Single-page app:** the browser loads one HTML page once, and JavaScript draws each view and
  changes the URL without reloading the page.
- **React Router:** maps URLs such as `/filings/<accession number>` to the page component that
  shows them.
- **TanStack Query:** fetches API data and remembers it, so going back to a page is instant and a
  failed request is retried. It also tracks loading and error states for each request.
- **openapi-typescript and openapi-fetch:** the first reads the API's machine-readable
  description (OpenAPI) and writes matching TypeScript types; the second makes requests checked
  against those types, so a wrong path or field name fails to compile.
- **Vitest and Testing Library:** a test runner, plus helpers that render a page the way a user
  sees it and find elements by their visible text or role.
- **oxlint:** a very fast linter written in Rust (the frontend's counterpart to ruff). Vite's
  template uses it by default.
