import { useCallback, useEffect, useState } from "react"
import { useRouter } from "next/navigation"

import { LEAVE_REQUEST } from "@/lib/leave-request"

/**
 * Asks before unsaved edits are left behind: on a closed or reloaded tab
 * (the browser's own prompt) and on a click on any link to another page of
 * the portal, the sidebar's included, and on a shortcut that opens one. The page shows its dialog while
 * `pending` is set and calls `leave` or `stay`.
 *
 * The browser's Back button is not covered: the App Router offers no way to
 * hold it.
 */
export function useLeaveGuard(dirty: boolean) {
  const router = useRouter()
  const [pending, setPending] = useState<string | null>(null)

  useEffect(() => {
    if (!dirty) return
    const onUnload = (e: BeforeUnloadEvent) => {
      e.preventDefault()
    }
    const onClick = (e: MouseEvent) => {
      if (e.defaultPrevented || e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return
      const link = e.target instanceof Element ? e.target.closest("a[href]") : null
      if (!(link instanceof HTMLAnchorElement)) return
      if ((link.target && link.target !== "_self") || link.hasAttribute("download")) return
      const url = new URL(link.href, window.location.href)
      if (url.origin !== window.location.origin || url.pathname === window.location.pathname) return
      // Before the link's own handler, which would navigate.
      e.preventDefault()
      e.stopPropagation()
      setPending(`${url.pathname}${url.search}${url.hash}`)
    }
    const onRequest = (e: Event) => {
      e.preventDefault()
      setPending((e as CustomEvent<string>).detail)
    }
    window.addEventListener("beforeunload", onUnload)
    document.addEventListener(LEAVE_REQUEST, onRequest)
    document.addEventListener("click", onClick, true)
    return () => {
      window.removeEventListener("beforeunload", onUnload)
      document.removeEventListener("click", onClick, true)
      document.removeEventListener(LEAVE_REQUEST, onRequest)
    }
  }, [dirty])

  const ask = useCallback((href: string) => setPending(href), [])
  const stay = useCallback(() => setPending(null), [])
  const leave = useCallback(() => {
    if (pending !== null) router.push(pending)
    setPending(null)
  }, [pending, router])

  return { pending, ask, stay, leave }
}
