"use client"

import { useCallback, useMemo } from "react"
import { useTranslations } from "next-intl"
import { usePathname, useRouter, useSearchParams } from "next/navigation"

import {
  type SelectedTurn,
  type TurnFilters,
  TurnListPanel,
  filtersFromParams,
  filtersToParams,
} from "@/components/traces/turn-list-panel"

/**
 * Platform administrators' list of chat turns, with each turn's trace.
 * Filters and the open turn are kept in the address (``?tab=traces&…``).
 */
export function AdminTraces() {
  const t = useTranslations("traces")
  const router = useRouter()
  const pathname = usePathname()
  const searchParams = useSearchParams()
  const filters = useMemo(() => filtersFromParams(new URLSearchParams(searchParams.toString())), [searchParams])
  const selected = useMemo<SelectedTurn | null>(() => {
    const raw = searchParams.get("turn")
    if (!raw || !raw.includes("/")) return null
    const [conversationId, turnId] = raw.split("/", 2)
    return conversationId && turnId ? { conversationId, turnId } : null
  }, [searchParams])

  const replace = useCallback(
    (params: URLSearchParams) => {
      const qs = params.toString()
      router.replace(qs ? `${pathname}?${qs}` : pathname, { scroll: false })
    },
    [router, pathname],
  )

  const onFiltersChange = useCallback(
    (next: TurnFilters) => replace(filtersToParams(next, new URLSearchParams(searchParams.toString()))),
    [replace, searchParams],
  )
  const onSelect = useCallback(
    (turn: SelectedTurn | null) => {
      const params = new URLSearchParams(searchParams.toString())
      if (turn) params.set("turn", `${turn.conversationId}/${turn.turnId}`)
      else params.delete("turn")
      replace(params)
    },
    [replace, searchParams],
  )

  return (
    <TurnListPanel
      listUrl="/api/admin/traces"
      traceUrl={(turn) =>
        `/api/admin/traces/${encodeURIComponent(turn.conversationId)}/${encodeURIComponent(turn.turnId)}`
      }
      filters={filters}
      onFiltersChange={onFiltersChange}
      selected={selected}
      onSelect={onSelect}
      description={t("adminDescription")}
    />
  )
}
