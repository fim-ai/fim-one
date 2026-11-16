"use client"

import { useTranslations } from "next-intl"
import { Plus, Trash2 } from "lucide-react"
import { Button } from "@/components/ui/button"
import { Input } from "@/components/ui/input"
import { Textarea } from "@/components/ui/textarea"
import type { Intent } from "@/types/workflow-blueprint.generated"
import { InsertVariableBar, OutputVariableField, SectionHeader } from "./fields"
import type { NodeFormProps } from "./types"

/** Limits of the step; mirror `core/workflow/limits.py`. */
export const INTENT_MAX_INTENTS = 20
export const INTENT_MAX_NAME_CHARS = 100
export const INTENT_MAX_DESCRIPTION_CHARS = 500
export const INTENT_MAX_INSTRUCTIONS_CHARS = 2000

/**
 * An id for a new intent. Edges are attached to an intent by its id, so an
 * id is never one that was used before: an edge left behind by a removed
 * intent must not come to life on the next one added.
 */
export function newIntentId(intents: Intent[], now: number = Date.now()): string {
  const taken = new Set(intents.map((intent) => intent.id))
  let stamp = now
  while (taken.has(`intent_${stamp.toString(36)}`)) stamp += 1
  return `intent_${stamp.toString(36)}`
}

export function IntentClassifierForm({
  data,
  setField,
  otherNodes,
}: NodeFormProps<"intentClassifier">) {
  const t = useTranslations("workflows")
  const intents = data.intents ?? []
  const full = intents.length >= INTENT_MAX_INTENTS

  const setIntent = (index: number, patch: Partial<Intent>) =>
    setField(
      "intents",
      intents.map((intent, i) => (i === index ? { ...intent, ...patch } : intent)),
    )

  return (
    <div className="space-y-3">
      <SectionHeader label={t("configSectionIntentText")} />
      <div className="space-y-1.5">
        <label className="text-xs font-medium">{t("configIntentQuery")}</label>
        <Textarea
          className="text-xs resize-none"
          rows={3}
          placeholder={t("configIntentQueryPlaceholder")}
          value={data.query_template ?? ""}
          onChange={(e) => setField("query_template", e.target.value)}
        />
        <InsertVariableBar
          otherNodes={otherNodes}
          onInsert={(ref) => setField("query_template", (data.query_template ?? "") + ref)}
        />
      </div>

      <SectionHeader label={t("configSectionIntents")} />
      <div className="space-y-2">
        {intents.map((intent, i) => (
          <div key={intent.id} className="space-y-1.5 rounded-md border border-border p-2">
            <div className="flex items-center gap-1.5">
              <Input
                className="h-7 text-xs flex-1"
                placeholder={t("configIntentName")}
                aria-label={t("configIntentName")}
                maxLength={INTENT_MAX_NAME_CHARS}
                value={intent.name ?? ""}
                onChange={(e) => setIntent(i, { name: e.target.value })}
              />
              <Button
                variant="ghost"
                size="icon-sm"
                className="h-7 w-7 shrink-0"
                aria-label={t("configIntentRemove")}
                onClick={() =>
                  setField(
                    "intents",
                    intents.filter((_, j) => j !== i),
                  )
                }
              >
                <Trash2 className="h-3 w-3 text-destructive" />
              </Button>
            </div>
            <Textarea
              className="text-xs resize-none"
              rows={2}
              placeholder={t("configIntentDescription")}
              aria-label={t("configIntentDescription")}
              maxLength={INTENT_MAX_DESCRIPTION_CHARS}
              value={intent.description ?? ""}
              onChange={(e) => setIntent(i, { description: e.target.value })}
            />
          </div>
        ))}
        <Button
          variant="outline"
          size="sm"
          className="h-7 w-full gap-1 text-xs"
          disabled={full}
          onClick={() =>
            setField("intents", [...intents, { id: newIntentId(intents), name: "", description: "" }])
          }
        >
          <Plus className="h-3 w-3" />
          {t("configIntentAdd")}
        </Button>
        <p className="text-[10px] text-muted-foreground/60">
          {t("configIntentsHint", { max: INTENT_MAX_INTENTS })}
        </p>
      </div>

      <div className="space-y-1.5">
        <label className="text-xs font-medium">{t("configIntentInstructions")}</label>
        <Textarea
          className="text-xs resize-none"
          rows={2}
          placeholder={t("configIntentInstructionsPlaceholder")}
          maxLength={INTENT_MAX_INSTRUCTIONS_CHARS}
          value={data.instructions ?? ""}
          onChange={(e) => setField("instructions", e.target.value)}
        />
      </div>

      <OutputVariableField
        value={data.output_variable}
        onChange={(v) => setField("output_variable", v)}
      />
    </div>
  )
}
