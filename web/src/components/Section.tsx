import type { ReactNode, Ref } from 'react'
import styles from './Section.module.css'

/** A named part of a page: its title in the narrow left column, its content beside it (above it
 * on a phone). With an `id`, the title also names the section to screen readers. */
export function Section({
  title,
  id,
  headingRef,
  aside,
  children,
}: {
  title: ReactNode
  id?: string
  /** For moving focus to the title, once what had it is gone. */
  headingRef?: Ref<HTMLHeadingElement>
  /** A line under the title, such as a link to the rest. */
  aside?: ReactNode
  children: ReactNode
}) {
  return (
    <section className={styles.section} aria-labelledby={id}>
      <div className={styles.label}>
        <h2 id={id} ref={headingRef} tabIndex={headingRef ? -1 : undefined}>
          {title}
        </h2>
        {aside && <p>{aside}</p>}
      </div>
      <div className={styles.body}>{children}</div>
    </section>
  )
}
