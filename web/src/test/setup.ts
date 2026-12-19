import '@testing-library/jest-dom/vitest'
import { cleanup } from '@testing-library/react'
import { afterEach, vi } from 'vitest'

// jsdom lays nothing out, so it has no scrolling; links to a part of a page call this.
Element.prototype.scrollIntoView = vi.fn()

afterEach(() => {
  cleanup()
  vi.mocked(Element.prototype.scrollIntoView).mockClear()
  vi.unstubAllGlobals()
  document.title = '' // so each test sees only the titles its own pages set
})
