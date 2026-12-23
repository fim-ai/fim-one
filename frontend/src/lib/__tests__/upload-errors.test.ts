import { describe, expect, it } from "vitest"

import { ApiError } from "../api"
import { uploadFailure } from "../upload-errors"
import en from "../../../messages/en/errors.json"
import zh from "../../../messages/zh/errors.json"
import ja from "../../../messages/ja/errors.json"
import ko from "../../../messages/ko/errors.json"
import de from "../../../messages/de/errors.json"
import fr from "../../../messages/fr/errors.json"

const messages = en as Record<string, string>
const tError = Object.assign(
  (key: string, args: Record<string, unknown> = {}) =>
    (messages[key] ?? `errors.${key}`).replace(/\{(\w+)\}/g, (_m, k: string) => String(args[k] ?? "")),
  { has: (key: string) => key in messages },
)

describe("attachment upload failures", () => {
  it("a refusal shows the server's reason and is not offered again", () => {
    const err = new ApiError(422, "unpacks too large", "document_archive_limit")
    expect(uploadFailure(err, tError)).toEqual({ message: messages.document_archive_limit, retryable: false })
    const big = new ApiError(413, "too big", "file_too_large", { max_mb: 50 })
    expect(uploadFailure(big, tError)).toEqual({ message: "File too large (max 50 MB).", retryable: false })
  })

  it("a refusal without a known code shows the server's text", () => {
    expect(uploadFailure(new ApiError(400, "No filename", "something_new"), tError)).toEqual({
      message: "No filename",
      retryable: false,
    })
  })

  it.each([
    [500, true],
    [502, true],
    [401, true],
    [408, true],
    [429, true],
  ])("status %i can be tried again", (status, retryable) => {
    expect(uploadFailure(new ApiError(status, "x"), tError).retryable).toBe(retryable)
  })

  it("a network failure can be tried again", () => {
    expect(uploadFailure(new TypeError("Failed to fetch"), tError)).toEqual({
      message: "Failed to fetch",
      retryable: true,
    })
  })

  it.each(Object.entries({ zh, ja, ko, de, fr }))("%s has a message for every upload refusal", (_l, msgs) => {
    for (const code of ["no_filename", "unsupported_file_type", "file_too_large", "document_archive_limit"]) {
      expect((msgs as Record<string, string>)[code]).toBeTruthy()
    }
  })
})
