/** What a full bar stands for: the largest share shown, but at least 10%, so a table of small
 * chances doesn't look like a table of large ones. */
export function barScale(shares: (number | null)[]): number {
  return Math.max(0.1, ...shares.map((share) => share ?? 0))
}
