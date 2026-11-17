import { NextResponse, type NextRequest } from "next/server"

import { embedKeyParam, frameAncestors } from "@/lib/embed/frame-policy"

const API_BACKEND = process.env.NEXT_PUBLIC_API_URL || "http://localhost:8000"
// A key's origins are read again after this long.
const CACHE_MS = 30_000

const cache = new Map<string, { origins: string[]; at: number }>()

async function originsFor(key: string): Promise<string[]> {
  const hit = cache.get(key)
  if (hit && Date.now() - hit.at < CACHE_MS) return hit.origins
  let origins: string[] = []
  try {
    const res = await fetch(
      `${API_BACKEND}/api/embed/frame-policy?key=${encodeURIComponent(key)}`,
      { cache: "no-store" },
    )
    if (res.ok) {
      const body: unknown = await res.json()
      const list = (body as { origins?: unknown }).origins
      if (Array.isArray(list)) origins = list.filter((o): o is string => typeof o === "string")
    }
  } catch {
    // Cannot ask: nobody may frame the page.
    origins = []
  }
  if (cache.size > 1000) cache.clear()
  cache.set(key, { origins, at: Date.now() })
  return origins
}

/** The embedded chat may be framed by its key's origins and nobody else. */
export async function middleware(request: NextRequest): Promise<NextResponse> {
  const key = embedKeyParam(request.nextUrl.searchParams)
  const response = NextResponse.next()
  response.headers.set(
    "Content-Security-Policy",
    frameAncestors(key ? await originsFor(key) : []),
  )
  return response
}

export const config = {
  matcher: ["/embed/:path*"],
}
