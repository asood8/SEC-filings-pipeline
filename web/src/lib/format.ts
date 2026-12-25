const dateFormat = new Intl.DateTimeFormat('en-US', {
  year: 'numeric',
  month: 'short',
  day: 'numeric',
  timeZone: 'UTC',
})

const dateTimeFormat = new Intl.DateTimeFormat('en-US', {
  dateStyle: 'medium',
  timeStyle: 'short',
})

/** A date-only value like "2026-09-28". Formatted in UTC, so it never shifts a day. */
export function formatDate(isoDate: string): string {
  return dateFormat.format(new Date(`${isoDate}T00:00:00Z`))
}

const dayFormat = new Intl.DateTimeFormat('en-US', { dateStyle: 'medium' })

/** The day of a timestamp, in the reader's time zone: "Nov 6, 2026". */
export function formatDayOf(isoDateTime: string): string {
  return dayFormat.format(new Date(isoDateTime))
}

/** The date `days` before today, in the reader's time zone, like "2026-09-28". */
export function isoDateDaysAgo(days: number, now = new Date()): string {
  const day = new Date(now.getFullYear(), now.getMonth(), now.getDate() - days)
  const pad = (n: number) => String(n).padStart(2, '0')
  return `${day.getFullYear()}-${pad(day.getMonth() + 1)}-${pad(day.getDate())}`
}

const changeFormat = new Intl.NumberFormat('en-US', {
  style: 'percent',
  maximumFractionDigits: 1,
  signDisplay: 'exceptZero',
})

/** How much a holding changed: "-12.3%", "+8%", or "New position" when there was none before;
 * null when either side is unknown. */
export function formatHoldingChange(
  before: number | null | undefined,
  after: number | null | undefined,
): string | null {
  if (before == null || after == null) return null
  if (before === 0) return 'New position'
  return changeFormat.format((after - before) / before)
}

/** A timestamp, shown in the reader's time zone. */
export function formatDateTime(isoDateTime: string): string {
  return dateTimeFormat.format(new Date(isoDateTime))
}

const easternFormat = new Intl.DateTimeFormat('en-US', {
  dateStyle: 'medium',
  timeStyle: 'short',
  timeZone: 'America/New_York',
})

const easternClockFormat = new Intl.DateTimeFormat('en-US', {
  timeStyle: 'short',
  timeZone: 'America/New_York',
})

/** Only the time, on the market's clock: "5:30 PM ET". */
export function formatEasternClock(isoDateTime: string): string {
  return `${easternClockFormat.format(new Date(isoDateTime))} ET`
}

const weekdayFormat = new Intl.DateTimeFormat('en-US', {
  weekday: 'long',
  month: 'long',
  day: 'numeric',
  timeZone: 'UTC',
})

/** A date-only value with its weekday: "Wednesday, October 28". */
export function formatWeekday(isoDate: string): string {
  return weekdayFormat.format(new Date(`${isoDate}T00:00:00Z`))
}

const weekdayNameFormat = new Intl.DateTimeFormat('en-US', {
  weekday: 'long',
  timeZone: 'UTC',
})

/** A date-only value's weekday: "Friday". */
export function formatWeekdayName(isoDate: string): string {
  return weekdayNameFormat.format(new Date(`${isoDate}T00:00:00Z`))
}

const dayAndMonthFormat = new Intl.DateTimeFormat('en-US', {
  month: 'long',
  day: 'numeric',
  timeZone: 'UTC',
})

/** A date-only value for a list's day: "November 6", with the year when it isn't this one. */
export function formatDayAndMonth(isoDate: string, now = new Date()): string {
  const day = dayAndMonthFormat.format(new Date(`${isoDate}T00:00:00Z`))
  const year = isoDate.slice(0, 4)
  return year === String(now.getFullYear()) ? day : `${day}, ${year}`
}

/** A timestamp on the market's clock, as companies announce calls: "Oct 21, 2026, 5:30 PM ET". */
export function formatEasternTime(isoDateTime: string): string {
  return `${easternFormat.format(new Date(isoDateTime))} ET`
}

// Fractional shares exist (dividend reinvestment, RSU vesting), down to thousandths.
const sharesFormat = new Intl.NumberFormat('en-US', {
  maximumFractionDigits: 4,
})

const priceFormat = new Intl.NumberFormat('en-US', {
  style: 'currency',
  currency: 'USD',
  minimumFractionDigits: 2,
  maximumFractionDigits: 4,
})

const centsFormat = new Intl.NumberFormat('en-US', {
  style: 'currency',
  currency: 'USD',
})

const dollarsFormat = new Intl.NumberFormat('en-US', {
  style: 'currency',
  currency: 'USD',
  maximumFractionDigits: 0,
})

export function formatShares(shares: number): string {
  return sharesFormat.format(shares)
}

/** A price per share, as filed: "$77.60", "$20.107". */
export function formatPrice(price: number): string {
  return priceFormat.format(price)
}

/** An amount of money: cents only below $1,000 ("$28.50", "$55,872"). */
export function formatMoney(amount: number): string {
  return (Math.abs(amount) < 1000 ? centsFormat : dollarsFormat).format(amount)
}

/** "Form 4", "Form 4/A"; 8-Ks are known by their number alone ("8-K", "8-K/A"). */
export function formLabel(formType: string): string {
  return /^4(\/A)?$/.test(formType) ? `Form ${formType}` : formType
}

/** An amendment (4/A, 8-K/A) of an earlier filing. */
export function isAmendment(formType: string): boolean {
  return formType.endsWith('/A')
}

export function edgarCompanyUrl(cik: number): string {
  return `https://www.sec.gov/cgi-bin/browse-edgar?action=getcompany&CIK=${cik}`
}
