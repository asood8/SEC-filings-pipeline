/** More or less, higher or lower: an arrow in the text's own color, since neither is good or bad
 * by itself. Screen readers get `label`, or nothing when the words beside it say it already. */
export function DirectionArrow({ up, label }: { up: boolean; label?: string }) {
  return (
    <>
      <span aria-hidden="true">{up ? '▲' : '▼'}</span>
      {label && <span className="visually-hidden">{label}</span>}
    </>
  )
}
