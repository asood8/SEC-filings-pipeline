import { Fragment } from 'react'
import type { ReportingOwner } from '../api/client'
import styles from './OwnerNames.module.css'

/**
 * A Form 4's reporting owners by their readable names ("Timothy D Cook"), each followed by who
 * they are to the company ("(Executive Chair, Director)", "(10% owner)") when the API knows it.
 * Hovering shows what the label shortened: the name as filed ("COOK TIMOTHY D"), since names
 * are reordered by rule, and an officer title as filed ("Chief Financial Officer" for "CFO").
 *
 * One element, so a table cell laid out as a flex row on phones wraps it as one line of text.
 */
export function OwnerNames({
  owners,
  most = owners.length,
}: {
  owners: ReportingOwner[]
  /** In a table: at most this many names, then "and 8 others" (named on hover, and on the
   * filing's page). A fund files with every entity between it and its owner. */
  most?: number
}) {
  // Never "and 1 other": the name takes no more room.
  const shown = owners.length > most + 1 ? owners.slice(0, most) : owners
  const others = owners.slice(shown.length)
  return (
    <span>
      {shown.map((owner, i) => (
        <Fragment key={owner.cik ?? owner.name}>
          {i > 0 && '; '}
          <span
            title={
              owner.name === owner.display_name
                ? undefined
                : `As filed: ${owner.name}`
            }
          >
            {owner.display_name}
          </span>
          {owner.relationship && (
            <>
              {' '}
              <span className={styles.relationship} title={filedTitle(owner)}>
                ({owner.relationship})
              </span>
            </>
          )}
        </Fragment>
      ))}
      {others.length > 0 && (
        <>
          {' '}
          <span
            className={styles.relationship}
            title={others.map((owner) => owner.display_name).join('; ')}
          >
            and {others.length} others
          </span>
        </>
      )}
    </span>
  )
}

/** The officer title as filed, when the label shows it shortened or tidied. */
function filedTitle(owner: ReportingOwner): string | undefined {
  const filed = owner.officer_title
  return filed && !owner.relationship?.includes(filed)
    ? `Title as filed: ${filed}`
    : undefined
}
