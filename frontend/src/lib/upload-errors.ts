import { ApiError } from "./api"
import { getErrorMessage, type TranslatorFn } from "./error-utils"

/**
 * Why an attachment upload failed, and whether trying again can help.
 *
 * A 4xx refusal (type, size, archive limits) answers the same file the same
 * way, so it is not offered again. Network failures, server errors, an
 * expired session (401), a timeout (408) and a rate limit (429) can pass on
 * another try.
 */
export function uploadFailure(err: unknown, tError: TranslatorFn): { message: string; retryable: boolean } {
  const message = getErrorMessage(err, tError)
  if (!(err instanceof ApiError)) return { message, retryable: true }
  const { status } = err
  const retryable = status >= 500 || status === 401 || status === 408 || status === 429 || status < 400
  return { message, retryable }
}
