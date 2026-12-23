"use client"

import { useState } from "react"
import { useTranslations, useFormatter } from "next-intl"
import { ShieldAlert, X } from "lucide-react"
import { useAuth } from "@/contexts/auth-context"
import { apiFetch, authApi, workflowApi } from "@/lib/api"
import type { SecurityNotice, SecurityNoticeItem } from "@/types/auth"

const NAMES_INLINE = 5

const activate = (path: string, method: "PUT" | "PATCH") =>
  apiFetch(path, { method, body: JSON.stringify({ is_active: true }) })

/** How each item of a kind is turned back on from the notice, where it can be. */
const TURN_BACK_ON: Record<string, (id: string) => Promise<unknown>> = {
  workflow_access: (id) => workflowApi.resumeAccess(id),
  agents_custom_endpoint: (id) => activate(`/api/agents/${id}`, "PUT"),
  connectors: (id) => activate(`/api/connectors/${id}`, "PUT"),
  mcp_servers: (id) => activate(`/api/mcp-servers/${id}`, "PUT"),
  channels: (id) => activate(`/api/channels/${id}`, "PATCH"),
  api_keys: (id) => activate(`/api/me/api-keys/${id}/active`, "PATCH"),
  skills: (id) => activate(`/api/skills/${id}`, "PUT"),
  workflows_inline: (id) =>
    apiFetch(`/api/workflows/${id}`, { method: "PUT", body: JSON.stringify({ status: "active" }) }),
}

/** Kinds put back through the notice's own restore call, one item at a time. */
const PUT_BACK: Record<string, { item: "shared" | "subscription"; restorable: "restorable_shared" | "restorable_subscriptions" }> = {
  shared: { item: "shared", restorable: "restorable_shared" },
  subscriptions: { item: "subscription", restorable: "restorable_subscriptions" },
}

type Entry = SecurityNoticeItem["items"][number]

function labelOf(i: Entry): string {
  const extra = i.role ?? i.org_name
  return extra ? `${i.name} (${extra})` : i.name
}

function namesOf(item: SecurityNoticeItem, more: (count: number) => string): string {
  const names = item.items.slice(0, NAMES_INLINE).map(labelOf)
  const rest = item.count - names.length
  return rest > 0 ? `${names.join(", ")}, ${more(rest)}` : names.join(", ")
}

/**
 * Shown after an emailed code first verified the account's address: what was
 * switched off then, and how to turn each back on. Stays until dismissed.
 */
export function SecurityNoticeBanner() {
  const { user, updateUser } = useAuth()
  const notice = user?.security_notice
  if (!notice) return null
  return <NoticeBody notice={notice} onDismissed={() => updateUser({ security_notice: null })} />
}

export function NoticeBody({ notice, onDismissed }: { notice: SecurityNotice; onDismissed: () => void }) {
  const t = useTranslations("securityNotice")
  const tLayout = useTranslations("layout")
  const format = useFormatter()
  const [open, setOpen] = useState(false)
  const [done, setDone] = useState<Record<string, boolean>>({})
  const [error, setError] = useState(false)
  const [skipped, setSkipped] = useState<string[]>([])
  const [notPutBack, setNotPutBack] = useState<string[]>([])

  const run = async (key: string, action: () => Promise<unknown>) => {
    setError(false)
    try {
      await action()
      setDone((prev) => ({ ...prev, [key]: true }))
    } catch {
      setError(true)
    }
  }

  /** Restore a kept setting; one the server could not put back is reported, not marked done. */
  const restore = async (key: string, action: () => ReturnType<typeof authApi.restoreFromSecurityNotice>) => {
    setError(false)
    try {
      const res = await action()
      if (res?.data?.skipped?.length) {
        setSkipped((prev) => (prev.includes(key) ? prev : [...prev, key]))
        return
      }
      setSkipped((prev) => prev.filter((k) => k !== key))
      setDone((prev) => ({ ...prev, [key]: true }))
    } catch {
      setError(true)
    }
  }

  const dismiss = async () => {
    try {
      await authApi.dismissSecurityNotice()
      onDismissed()
    } catch {
      setError(true)
    }
  }

  /** Share again or subscribe again; one the server refused is named, and stays offered. */
  const putBack = async (doneKey: string, item: "shared" | "subscription", it: Entry) => {
    setError(false)
    try {
      const res = await authApi.restoreFromSecurityNotice(item, {
        resource_type: it.type ?? "",
        resource_id: it.id,
      })
      if (res?.data?.skipped?.length) {
        setNotPutBack((prev) => (prev.includes(it.name) ? prev : [...prev, it.name]))
        return
      }
      setDone((prev) => ({ ...prev, [doneKey]: true }))
    } catch {
      setError(true)
    }
  }

  const more = (count: number) => t("more", { count })
  const alreadyOn = new Set(notice.turned_back_on ?? [])
  const date = format.dateTime(new Date(notice.at), { dateStyle: "medium", timeStyle: "short" })
  const signIn = notice.sign_in ?? {}
  const lines: string[] = []
  if (signIn.password_removed) lines.push(t("signInPassword"))
  if (signIn.second_factor_removed) lines.push(t("signInSecondFactor"))
  if (signIn.providers_unlinked?.length) {
    lines.push(t("signInProviders", { providers: signIn.providers_unlinked.join(", ") }))
  }
  if (signIn.organizations_left?.length) {
    lines.push(
      t("signInOrganizations", { names: signIn.organizations_left.map((o) => o.name).join(", ") }),
    )
  }
  const entries: { key: string; text: string; kind: string; items: SecurityNoticeItem["items"] }[] = []
  if (signIn.api_keys?.length) {
    const keys = signIn.api_keys
    entries.push({
      key: "api_keys",
      kind: "api_keys",
      text: t("signInApiKeys", { names: keys.map((k) => k.name).join(", ") }),
      items: keys,
    })
  }
  for (const item of notice.items) {
    entries.push({
      key: item.kind,
      kind: item.kind,
      text: t(`kind_${item.kind}`, { names: namesOf(item, more), count: item.count }),
      items: item.items,
    })
  }

  return (
    <div
      role="status"
      data-testid="security-notice"
      className="border-b border-amber-500/30 bg-amber-500/15 px-4 py-2 text-sm text-amber-900 dark:text-amber-200 shrink-0"
    >
      <div className="flex items-start gap-3">
        <ShieldAlert className="mt-0.5 h-4 w-4 shrink-0" />
        <div className="flex-1 space-y-1">
          <p className="font-medium">{t("title", { date })}</p>
          <p>{t("intro")}</p>
          <button type="button" className="underline underline-offset-2" onClick={() => setOpen((v) => !v)}>
            {open ? t("hideDetails") : t("details")}
          </button>
          {open && (
            <ul className="list-disc space-y-1 pl-5">
              {lines.map((line) => (
                <li key={line}>{line}</li>
              ))}
              {entries.map((entry) => {
                const turnOn = TURN_BACK_ON[entry.kind]
                const back = PUT_BACK[entry.kind]
                const offered = back
                  ? entry.items.filter((it) => (notice[back.restorable] ?? []).includes(`${it.type}:${it.id}`))
                  : []
                return (
                  <li key={entry.key}>
                    {entry.text}
                    {back && offered.length > 0 && (
                      <span className="ml-2 inline-flex flex-wrap gap-2">
                        {offered.map((it) => {
                          const doneKey = `${entry.kind}:${it.type}:${it.id}`
                          return (
                            <button
                              key={doneKey}
                              type="button"
                              disabled={done[doneKey]}
                              className="rounded border border-amber-600/40 px-1.5 py-0.5 text-xs hover:bg-amber-500/20 disabled:opacity-60"
                              onClick={() => putBack(doneKey, back.item, it)}
                            >
                              {it.name}:{" "}
                              {done[doneKey]
                                ? t("restored")
                                : back.item === "shared"
                                  ? t("shareAgain")
                                  : t("subscribeAgain")}
                            </button>
                          )
                        })}
                      </span>
                    )}
                    {turnOn && (
                      <span className="ml-2 inline-flex flex-wrap gap-2">
                        {entry.items.map((it) => {
                          const doneKey = `${entry.kind}:${it.id}`
                          const isOn = done[doneKey] || alreadyOn.has(doneKey)
                          return (
                            <button
                              key={it.id}
                              type="button"
                              disabled={isOn}
                              className="rounded border border-amber-600/40 px-1.5 py-0.5 text-xs hover:bg-amber-500/20 disabled:opacity-60"
                              onClick={() => run(doneKey, () => turnOn(it.id))}
                            >
                              {it.name}: {isOn ? t("resumed") : t("resume")}
                            </button>
                          )
                        })}
                      </span>
                    )}
                  </li>
                )
              })}
            </ul>
          )}
          {notice.restorable.length > 0 && (
            <div className="flex flex-wrap gap-2 pt-1">
              {notice.restorable.map((key) => (
                <button
                  key={key}
                  type="button"
                  disabled={done[key]}
                  className="rounded border border-amber-600/40 px-2 py-0.5 text-xs hover:bg-amber-500/20 disabled:opacity-60"
                  onClick={() => restore(key, () => authApi.restoreFromSecurityNotice(key))}
                >
                  {done[key]
                    ? t("restored")
                    : key === "system_instructions"
                      ? t("restoreSystemInstructions")
                      : t("restoreDefaultAgent")}
                </button>
              ))}
            </div>
          )}
          {skipped.includes("default_agent") && <p>{t("defaultAgentUnavailable")}</p>}
          {notPutBack.length > 0 && <p>{t("notPutBack", { names: notPutBack.join(", ") })}</p>}
          {error && <p className="text-destructive">{t("failed")}</p>}
        </div>
        <button
          type="button"
          onClick={dismiss}
          className="shrink-0 rounded p-0.5 transition-colors hover:bg-amber-500/20"
          aria-label={tLayout("dismiss")}
        >
          <X className="h-3.5 w-3.5" />
        </button>
      </div>
    </div>
  )
}
