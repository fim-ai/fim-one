"use client"

/**
 * Previews of deliverables that need the server:
 *
 * - HTML runs in an `<iframe sandbox="allow-scripts">` loaded from the
 *   preview endpoint through a short-lived signed link. The response carries
 *   `Content-Security-Policy: sandbox`, so the page has an opaque origin
 *   (no access to this app's storage, cookies or parent window), cannot
 *   make requests of its own or open pop-ups, and loads scripts and styles
 *   only from itself and three public CDNs, even if opened directly. It can
 *   still navigate its own frame elsewhere.
 * - Word / Excel / PowerPoint are converted to Markdown on the server and
 *   rendered here. Layout, styles and embedded charts are not reproduced:
 *   the preview shows the text, headings and tables, and no remote images;
 *   the download keeps the original file.
 */

import { useEffect, useState } from "react"
import { useTranslations } from "next-intl"
import { File, Loader2 } from "lucide-react"
import { MarkdownContent } from "@/lib/markdown"
import { artifactApi, type ArtifactOfficePreview } from "@/lib/api"
import { ACCESS_TOKEN_KEY, getApiBaseUrl } from "@/lib/constants"

const OFFICE_EXTS = new Set(["docx", "xlsx", "pptx"])

/** Whether the server renders a Markdown preview of this file (Word, Excel, PowerPoint). */
export function isOfficePreviewable(name: string): boolean {
  return OFFICE_EXTS.has(name.split(".").pop()?.toLowerCase() ?? "")
}

/**
 * Fetch an artifact with the session token; when that is refused (an
 * expired access token), through a signed link, whose request refreshes
 * the session first.
 */
export async function fetchArtifact(artifactUrl: string): Promise<Response> {
  const token = typeof window !== "undefined" ? localStorage.getItem(ACCESS_TOKEN_KEY) : null
  const headers: Record<string, string> = {}
  if (token) headers["Authorization"] = `Bearer ${token}`
  let res = await fetch(`${getApiBaseUrl()}${artifactUrl}`, { headers })
  if (res.status === 401) {
    const link = await artifactApi.link(artifactUrl)
    res = await fetch(`${getApiBaseUrl()}${link.url}`)
  }
  if (!res.ok) throw new Error(`Failed to fetch artifact: ${res.status}`)
  return res
}

/** Open an artifact through a signed link (a plain navigation cannot send the token). */
export async function openArtifactLink(artifactUrl: string): Promise<void> {
  const link = await artifactApi.link(artifactUrl)
  window.open(`${getApiBaseUrl()}${link.url}`, "_blank", "noopener,noreferrer")
}

export function HtmlArtifactFrame({ url, name }: { url: string; name: string }) {
  const t = useTranslations("artifacts")
  const [src, setSrc] = useState<string | null>(null)
  const [failed, setFailed] = useState(false)

  useEffect(() => {
    let cancelled = false
    setSrc(null)
    setFailed(false)
    artifactApi
      .link(url)
      .then((link) => { if (!cancelled) setSrc(`${getApiBaseUrl()}${link.preview_url}`) })
      .catch(() => { if (!cancelled) setFailed(true) })
    return () => { cancelled = true }
  }, [url])

  if (failed) return <PreviewUnavailable label={t("previewUnavailable")} />
  if (!src) return <PreviewLoading />
  return (
    <iframe
      src={src}
      sandbox="allow-scripts"
      referrerPolicy="no-referrer"
      className="h-full min-h-[400px] w-full rounded border border-border"
      title={name}
    />
  )
}

export function OfficeArtifactPreview({ url }: { url: string }) {
  const t = useTranslations("artifacts")
  const [preview, setPreview] = useState<ArtifactOfficePreview | null>(null)
  const [failed, setFailed] = useState(false)

  useEffect(() => {
    let cancelled = false
    setPreview(null)
    setFailed(false)
    artifactApi
      .officePreview(url)
      .then((p) => { if (!cancelled) setPreview(p) })
      .catch(() => { if (!cancelled) setFailed(true) })
    return () => { cancelled = true }
  }, [url])

  if (failed) return <PreviewUnavailable label={t("previewUnavailable")} />
  if (!preview) return <PreviewLoading />
  return (
    <div className="space-y-2">
      <p className="text-xs text-muted-foreground">{t("officePreviewNote")}</p>
      <MarkdownContent content={preview.content} localImagesOnly />
      {preview.truncated && <p className="text-xs text-muted-foreground">{t("previewTruncated")}</p>}
    </div>
  )
}

function PreviewLoading() {
  return (
    <div className="flex h-full min-h-32 items-center justify-center">
      <Loader2 className="h-7 w-7 animate-spin text-muted-foreground" />
    </div>
  )
}

function PreviewUnavailable({ label }: { label: string }) {
  return (
    <div className="flex h-full flex-col items-center justify-center gap-3 py-12 text-center">
      <File className="h-12 w-12 text-muted-foreground/30" />
      <p className="text-sm text-muted-foreground">{label}</p>
    </div>
  )
}
