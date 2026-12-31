import styles from './SummaryText.module.css'

/** How a warning names what was summarized, and says that it lacks a number or a name. */
const SOURCES = {
  filing: {
    original: 'the original',
    numbers: "weren't found in the filing's text",
    names: "the filing's text doesn't",
  },
  transcript: {
    original: 'the transcript',
    numbers: 'not in the transcript',
    names: "the transcript doesn't",
  },
}

/** An automated summary: its text, its key points, and a warning for each number or name in it
 * that the source doesn't have. */
export function SummaryText({
  source,
  summary,
  keyPoints,
  unverifiedNumbers,
  unknownNames,
}: {
  source: keyof typeof SOURCES
  summary: string
  keyPoints: string[]
  unverifiedNumbers: string[]
  unknownNames: string[]
}) {
  const words = SOURCES[source]
  return (
    <>
      <p className={styles.summary}>{summary}</p>
      {keyPoints.length > 0 && (
        <ul className={styles.points}>
          {keyPoints.map((point) => (
            <li key={point}>{point}</li>
          ))}
        </ul>
      )}
      {unverifiedNumbers.length > 0 && (
        <p className="fine-print">
          Check these numbers against {words.original}:{' '}
          {unverifiedNumbers.join(', ')}. They appear in the summary but{' '}
          {words.numbers}.
        </p>
      )}
      {unknownNames.length > 0 && (
        <p className="fine-print">
          Check these names against {words.original}: {unknownNames.join(', ')}.
          The summary uses them, but {words.names}.
        </p>
      )}
    </>
  )
}
