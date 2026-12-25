import type { ReactNode } from 'react'
import styles from './ShareBar.module.css'

/** A share as a bar with its figure beside it, and a line where the usual share is. The bar is
 * only a picture of the table's figures, so screen readers skip it. `scale` is the share a full
 * bar stands for: the same for every row of a table (`barScale`). */
export function ShareBar({
  share,
  usual,
  scale,
  title,
  children,
}: {
  share: number
  usual: number | null
  scale: number
  title: string
  children: ReactNode
}) {
  const width = (value: number) => `${Math.min(1, value / scale) * 100}%`
  return (
    <span className={styles.cell} title={title}>
      <span className={styles.track} aria-hidden="true">
        <span className={styles.fill} style={{ width: width(share) }} />
        {usual !== null && (
          <span className={styles.usual} style={{ left: width(usual) }} />
        )}
      </span>
      <span className={styles.value}>{children}</span>
    </span>
  )
}
