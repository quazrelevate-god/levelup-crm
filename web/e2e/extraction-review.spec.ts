import { expect, test, type Page } from '@playwright/test'

import { extractionReview, stubApi, type StubOptions } from './fixtures/api'

/**
 * The extraction review queue (docs/18).
 *
 * What these cover is the promise the brief made: the AI never silently
 * overwrites a value a person entered. So the assertions are about what the
 * reviewer can *see* before deciding — both values side by side, and which one
 * is the one already on the lead — and about the two outcomes being distinct
 * actions rather than one button with a modifier.
 */

async function signIn(page: Page, options: StubOptions = {}) {
  const stub = await stubApi(page, options)
  await page.goto('/login')
  await page.getByLabel('Email').fill('owner@example.com')
  await page.getByLabel('Password').fill('correct-horse-battery-staple')
  await page.getByRole('button', { name: 'Sign in' }).click()
  await expect(page.getByRole('heading', { name: 'Leads' })).toBeVisible()
  return stub
}

test.describe('the queue', () => {
  test('a waiting row shows both values and says they differ', async ({ page }) => {
    await signIn(page, { extractionMode: 'review', extractionReviews: [extractionReview()] })
    await page.goto('/extraction-reviews')

    await expect(page.getByRole('heading', { name: 'Extraction review' })).toBeVisible()
    // The value already on the lead, and the one the agent heard. Both, named.
    await expect(page.getByText('On the lead when the call ended')).toBeVisible()
    await expect(page.getByText('Screenwriting')).toBeVisible()
    await expect(page.getByLabel('What the AI heard')).toHaveValue('Breakthrough Filmmaking')
    await expect(page.getByText('Differs')).toBeVisible()
    // Which question produced the answer, and how sure the agent was.
    await expect(page.getByText('Interested Course')).toBeVisible()
    await expect(page.getByText('confidence 72%')).toBeVisible()
  })

  test('a row whose values agree is called out rather than left to be noticed', async ({
    page,
  }) => {
    await signIn(page, {
      extractionMode: 'review',
      extractionReviews: [extractionReview({ original_value: 'Breakthrough Filmmaking' })],
    })
    await page.goto('/extraction-reviews')

    await expect(page.getByText('Same as stored')).toBeVisible()
  })

  test('an empty queue says why it might be empty', async ({ page }) => {
    await signIn(page)
    await page.goto('/extraction-reviews')

    await expect(page.getByText(/Nothing is waiting/)).toBeVisible()
  })

  test('accepting moves the row to the accepted tab', async ({ page }) => {
    await signIn(page, { extractionMode: 'review', extractionReviews: [extractionReview()] })
    await page.goto('/extraction-reviews')

    await page.getByRole('button', { name: 'Accept', exact: true }).click()
    await expect(page.getByText(/Nothing is waiting/)).toBeVisible()

    await page.getByRole('button', { name: 'Accepted' }).click()
    await expect(page.getByText('Breakthrough Filmmaking')).toBeVisible()
  })

  test('editing the extraction turns Accept into Accept edit', async ({ page }) => {
    await signIn(page, { extractionMode: 'review', extractionReviews: [extractionReview()] })
    await page.goto('/extraction-reviews')

    await page.getByLabel('What the AI heard').fill('Breakthrough Filmmaking (Level 2)')
    // The label changes because the action changed: this is no longer agreeing
    // with the agent, it is correcting it.
    await expect(page.getByRole('button', { name: 'Accept edit' })).toBeVisible()

    await page.getByRole('button', { name: 'Accept edit' }).click()
    await page.getByRole('button', { name: 'Accepted' }).click()
    await expect(page.getByText('Breakthrough Filmmaking (Level 2)')).toBeVisible()
  })

  test('rejecting asks for a reason before it commits', async ({ page }) => {
    await signIn(page, { extractionMode: 'review', extractionReviews: [extractionReview()] })
    await page.goto('/extraction-reviews')

    await page.getByRole('button', { name: 'Reject', exact: true }).click()
    await page.getByPlaceholder('Why? (optional)').fill('He said Screenwriting.')
    await page.getByRole('button', { name: 'Confirm reject' }).click()

    await page.getByRole('button', { name: 'Rejected', exact: true }).click()
    await expect(page.getByText('Reason: He said Screenwriting.')).toBeVisible()
  })

  test('?call= narrows the queue to one call', async ({ page }) => {
    await signIn(page, {
      extractionMode: 'review',
      extractionReviews: [
        extractionReview(),
        extractionReview({ id: 'review-2', call_id: 'other-call', extracted_value: 'Editing' }),
      ],
    })
    await page.goto('/extraction-reviews?call=other-call')

    await expect(page.getByText('Showing one call only.')).toBeVisible()
    await expect(page.getByLabel('What the AI heard')).toHaveValue('Editing')
  })
})

test.describe('the mode', () => {
  test('the settings card shows which mode is in use and how much is waiting', async ({ page }) => {
    await signIn(page, { extractionMode: 'review', extractionReviews: [extractionReview()] })
    await page.goto('/settings/voice-extraction')

    await expect(page.getByText('What a finished call does with what it heard')).toBeVisible()
    await expect(page.getByRole('button', { name: /Hold for review/ })).toHaveAttribute(
      'aria-pressed',
      'true',
    )
    await expect(page.getByText('1 value is waiting for a decision')).toBeVisible()
  })

  test('switching to review is read back from the server, not assumed', async ({ page }) => {
    await signIn(page)
    await page.goto('/settings/voice-extraction')

    await page.getByRole('button', { name: /Hold for review/ }).click()
    await expect(page.getByRole('button', { name: /Hold for review/ })).toHaveAttribute(
      'aria-pressed',
      'true',
    )
    await expect(page.getByRole('button', { name: /Apply automatically/ })).toHaveAttribute(
      'aria-pressed',
      'false',
    )
  })
})
