"use client"

import { useTranslations } from "next-intl"
import { Plus, Trash2 } from "lucide-react"
import { Button } from "@/components/ui/button"
import { Input } from "@/components/ui/input"
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select"
import { Switch } from "@/components/ui/switch"
import { Textarea } from "@/components/ui/textarea"
import type { HttpHeader } from "@/types/workflow-blueprint.generated"
import { InsertVariableBar, OutputVariableField, SectionHeader } from "./fields"
import type { NodeFormProps } from "./types"

export const HTTP_METHODS = ["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD"] as const
type HttpMethod = (typeof HTTP_METHODS)[number]

/** Limits of the step; mirror `core/workflow/limits.py`. */
export const HTTP_MAX_TIMEOUT_SECONDS = 120
export const HTTP_MAX_RESPONSE_KB = 5 * 1024
const HTTP_DEFAULT_TIMEOUT_SECONDS = 30
const HTTP_DEFAULT_RESPONSE_KB = 1024

// Mirrors `_SECRET_HEADER_NAME` in core/workflow/blueprint_v2.py: the server
// refuses to save such a header with a value that is not a variable.
const SECRET_HEADER_NAME =
  /(?:^|[-_])(?:auth|authorization|cookie|token|secret|password|passwd|credentials?|signature|apikey)(?:$|[-_])|api[-_]?key|access[-_]?key|auth[-_]?key|secret[-_]?key/i
const VARIABLE_REFERENCE = /\{\{\s*[a-zA-Z_][a-zA-Z0-9_.]*\s*\}\}/

/** Whether the server would refuse this header as a secret written in plain text. */
export function isPlainTextSecret(header: HttpHeader): boolean {
  const value = header.value ?? ""
  return (
    SECRET_HEADER_NAME.test(header.name) && value.trim() !== "" && !VARIABLE_REFERENCE.test(value)
  )
}

function boundedNumber(text: string, max: number): number | undefined {
  if (!text) return undefined
  const value = Number(text)
  if (!Number.isFinite(value) || value <= 0) return undefined
  return Math.min(value, max)
}

export function HttpRequestForm({ data, setField, otherNodes }: NodeFormProps<"httpRequest">) {
  const t = useTranslations("workflows")
  const method = (data.method ?? "GET") as HttpMethod
  const headers = data.headers ?? []
  const sendsBody = method !== "GET" && method !== "HEAD"

  const setHeader = (index: number, patch: Partial<HttpHeader>) =>
    setField(
      "headers",
      headers.map((header, i) => (i === index ? { ...header, ...patch } : header)),
    )

  return (
    <div className="space-y-3">
      <SectionHeader label={t("configSectionRequest")} />
      <div className="space-y-1.5">
        <label className="text-xs font-medium">{t("configHttpMethod")}</label>
        <Select value={method} onValueChange={(v) => setField("method", v as HttpMethod)}>
          <SelectTrigger className="w-full h-7 text-xs" data-testid="http-method">
            <SelectValue />
          </SelectTrigger>
          <SelectContent>
            {HTTP_METHODS.map((m) => (
              <SelectItem key={m} value={m}>
                {m}
              </SelectItem>
            ))}
          </SelectContent>
        </Select>
      </div>

      <div className="space-y-1.5">
        <label className="text-xs font-medium">{t("configHttpUrl")}</label>
        <Input
          className="h-7 text-xs"
          placeholder={t("configHttpUrlPlaceholder")}
          value={data.url ?? ""}
          onChange={(e) => setField("url", e.target.value)}
        />
        <InsertVariableBar
          otherNodes={otherNodes}
          onInsert={(ref) => setField("url", (data.url ?? "") + ref)}
        />
      </div>

      <div className="space-y-1.5">
        <div className="flex items-center justify-between">
          <label className="text-xs font-medium">{t("configHttpHeaders")}</label>
          <Button
            variant="ghost"
            size="sm"
            className="h-6 gap-1 px-1.5 text-[10px]"
            onClick={() => setField("headers", [...headers, { name: "", value: "" }])}
          >
            <Plus className="h-3 w-3" />
            {t("configHttpAddHeader")}
          </Button>
        </div>
        {headers.map((header, i) => {
          const plainSecret = isPlainTextSecret(header)
          return (
            <div key={i} className="space-y-1">
              <div className="flex items-center gap-1.5">
                <Input
                  className="h-7 text-xs flex-1"
                  placeholder={t("configHttpHeaderName")}
                  aria-label={t("configHttpHeaderName")}
                  value={header.name}
                  onChange={(e) => setHeader(i, { name: e.target.value })}
                />
                <Input
                  className="h-7 text-xs flex-1"
                  placeholder={t("configHttpHeaderValue")}
                  aria-label={t("configHttpHeaderValue")}
                  aria-invalid={plainSecret || undefined}
                  value={header.value ?? ""}
                  onChange={(e) => setHeader(i, { value: e.target.value })}
                />
                <Button
                  variant="ghost"
                  size="icon-sm"
                  className="h-7 w-7 shrink-0"
                  aria-label={t("configHttpRemoveHeader")}
                  onClick={() =>
                    setField(
                      "headers",
                      headers.filter((_, j) => j !== i),
                    )
                  }
                >
                  <Trash2 className="h-3 w-3 text-destructive" />
                </Button>
              </div>
              {plainSecret && (
                <p className="text-xs text-destructive">{t("configHttpSecretHeaderError")}</p>
              )}
            </div>
          )
        })}
        <p className="text-[10px] text-muted-foreground/60">{t("configHttpHeadersHint")}</p>
        <p className="text-[10px] text-muted-foreground/60">{t("configHttpEchoHint")}</p>
      </div>

      {sendsBody && (
        <div className="space-y-1.5">
          <label className="text-xs font-medium">{t("configHttpBody")}</label>
          <Textarea
            className="text-xs font-mono resize-none"
            rows={5}
            placeholder={t("configHttpBodyPlaceholder")}
            value={data.body ?? ""}
            onChange={(e) => setField("body", e.target.value)}
          />
          <InsertVariableBar
            otherNodes={otherNodes}
            onInsert={(ref) => setField("body", (data.body ?? "") + ref)}
          />
        </div>
      )}

      <SectionHeader label={t("configSectionLimits")} />
      <div className="grid grid-cols-2 gap-2">
        <div className="space-y-1.5">
          <label className="text-xs font-medium">{t("configHttpTimeoutSeconds")}</label>
          <Input
            className="h-7 text-xs"
            type="number"
            min={1}
            max={HTTP_MAX_TIMEOUT_SECONDS}
            placeholder={String(HTTP_DEFAULT_TIMEOUT_SECONDS)}
            value={data.timeout_seconds ?? ""}
            onChange={(e) =>
              setField("timeout_seconds", boundedNumber(e.target.value, HTTP_MAX_TIMEOUT_SECONDS))
            }
          />
        </div>
        <div className="space-y-1.5">
          <label className="text-xs font-medium">{t("configHttpMaxResponseKb")}</label>
          <Input
            className="h-7 text-xs"
            type="number"
            min={1}
            max={HTTP_MAX_RESPONSE_KB}
            placeholder={String(HTTP_DEFAULT_RESPONSE_KB)}
            value={data.max_response_bytes ? Math.round(data.max_response_bytes / 1024) : ""}
            onChange={(e) => {
              const kb = boundedNumber(e.target.value, HTTP_MAX_RESPONSE_KB)
              setField("max_response_bytes", kb === undefined ? undefined : Math.round(kb * 1024))
            }}
          />
        </div>
      </div>
      <p className="text-[10px] text-muted-foreground/60">
        {t("configHttpLimitsHint", {
          seconds: HTTP_MAX_TIMEOUT_SECONDS,
          megabytes: HTTP_MAX_RESPONSE_KB / 1024,
        })}
      </p>

      <div className="flex items-center justify-between gap-2">
        <label htmlFor="http-follow-redirects" className="text-xs font-medium">
          {t("configHttpFollowRedirects")}
        </label>
        <Switch
          id="http-follow-redirects"
          checked={data.follow_redirects !== false}
          onCheckedChange={(checked) => setField("follow_redirects", checked)}
        />
      </div>
      <div className="space-y-1">
        <div className="flex items-center justify-between gap-2">
          <label htmlFor="http-fail-on-error" className="text-xs font-medium">
            {t("configHttpFailOnError")}
          </label>
          <Switch
            id="http-fail-on-error"
            checked={data.fail_on_error_status !== false}
            onCheckedChange={(checked) => setField("fail_on_error_status", checked)}
          />
        </div>
        <p className="text-[10px] text-muted-foreground/60">{t("configHttpFailOnErrorHint")}</p>
      </div>

      <OutputVariableField
        value={data.output_variable}
        onChange={(v) => setField("output_variable", v)}
      />
    </div>
  )
}
