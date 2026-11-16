import { afterEach, beforeAll, describe, expect, it, vi } from "vitest"
import { cleanup, fireEvent, render, screen, within } from "@testing-library/react"
import { NextIntlClientProvider } from "next-intl"
import type { ReactElement } from "react"

import workflows from "../../../../../messages/en/workflows.json"
import errors from "../../../../../messages/en/errors.json"
import { defaultNodeData } from "@/lib/workflow-blueprint"
import { WORKFLOW_NODE_V2_TYPES } from "@/types/workflow-blueprint.generated"
import { HELD_STEP_TYPES, newHeldStep } from "../held-step"
import { newIntentId } from "../intent-classifier-form"
import { isPlainTextSecret } from "../http-request-form"
import { formForNodeType, NODE_FORMS } from "../registry"

/**
 * Every node type has one settings form, and each form writes the fields
 * the blueprint v2 schema names. The smoke cannot reach the approval form
 * while its switch is off, so it is exercised here.
 */

const api = vi.hoisted(() => ({
  connectors: [] as Array<Record<string, unknown>>,
}))

vi.mock("@/lib/api", () => {
  const none = () => Promise.resolve({ items: [], pages: 1 })
  return {
    connectorApi: {
      list: vi.fn(() => Promise.resolve({ items: api.connectors, pages: 1 })),
    },
    agentApi: { list: vi.fn(none) },
    kbApi: { list: vi.fn(none) },
    mcpServerApi: { list: vi.fn(none) },
    workflowApi: { listStepMcpTools: vi.fn(() => Promise.resolve([])) },
  }
})

vi.mock("@/contexts/auth-context", () => ({
  useAuth: () => ({ user: { id: "u1" } }),
}))

beforeAll(() => {
  // Radix (Slider, Popover) measures with ResizeObserver, which jsdom lacks.
  class ResizeObserverStub {
    observe() {}
    unobserve() {}
    disconnect() {}
  }
  vi.stubGlobal("ResizeObserver", ResizeObserverStub)
})

afterEach(() => {
  cleanup()
  api.connectors = []
})

function renderWithMessages(ui: ReactElement) {
  return render(
    <NextIntlClientProvider locale="en" messages={{ workflows, errors }}>
      {ui}
    </NextIntlClientProvider>,
  )
}

/** A message as it is shown: ICU quoting ('{{x}}') leaves no quote marks. */
const shown = (message: string) => message.replaceAll("'", "")

function renderForm(type: (typeof WORKFLOW_NODE_V2_TYPES)[number], data = defaultNodeData(type)) {
  const Form = formForNodeType(type)
  if (!Form) throw new Error(`no form for ${type}`)
  const setField = vi.fn()
  const setFields = vi.fn()
  renderWithMessages(<Form data={data} setField={setField} setFields={setFields} otherNodes={[]} />)
  return { setField, setFields }
}

describe("node settings forms", () => {
  it("has exactly one form per node type of the schema", () => {
    expect(Object.keys(NODE_FORMS).sort()).toEqual([...WORKFLOW_NODE_V2_TYPES].sort())
  })

  it("has no form for a node type the editor does not know", () => {
    expect(formForNodeType("webhook")).toBeNull()
    expect(formForNodeType("toString")).toBeNull()
    expect(formForNodeType(undefined)).toBeNull()
  })

  it.each(WORKFLOW_NODE_V2_TYPES)("renders the %s form from a new node's data", (type) => {
    const { setField, setFields } = renderForm(type)
    expect(setField).not.toHaveBeenCalled()
    expect(setFields).not.toHaveBeenCalled()
  })

  it("LLM: the prompt fields write prompt_template and system_prompt", () => {
    const { setField } = renderForm("llm")
    fireEvent.change(screen.getByPlaceholderText(workflows.configSystemPromptHint), {
      target: { value: "be brief" },
    })
    expect(setField).toHaveBeenLastCalledWith("system_prompt", "be brief")
    fireEvent.change(screen.getByPlaceholderText(/for variable interpolation$/), {
      target: { value: "hello" },
    })
    expect(setField).toHaveBeenLastCalledWith("prompt_template", "hello")
  })

  it("LLM: max tokens is a number, and empty clears it", () => {
    const { setField } = renderForm("llm")
    const maxTokens = screen.getByPlaceholderText("4096")
    fireEvent.change(maxTokens, { target: { value: "256" } })
    expect(setField).toHaveBeenLastCalledWith("max_tokens", 256)
    cleanup()
    const second = renderForm("llm", { ...defaultNodeData("llm"), max_tokens: 256 })
    fireEvent.change(screen.getByPlaceholderText("4096"), { target: { value: "" } })
    expect(second.setField).toHaveBeenLastCalledWith("max_tokens", undefined)
  })

  it("Start: adding a variable appends an optional string variable", () => {
    const { setField } = renderForm("start")
    fireEvent.click(screen.getByRole("button", { name: workflows.configAddVariable }))
    expect(setField).toHaveBeenLastCalledWith("variables", [
      { name: "", type: "string", required: false },
    ])
  })

  it("Start: renaming a variable keeps the others", () => {
    const { setField } = renderForm("start", {
      variables: [
        { name: "a", type: "string", required: true },
        { name: "b", type: "number", required: false },
      ],
    })
    fireEvent.change(screen.getAllByPlaceholderText(workflows.configVariableName)[1], {
      target: { value: "count" },
    })
    expect(setField).toHaveBeenLastCalledWith("variables", [
      { name: "a", type: "string", required: true },
      { name: "count", type: "number", required: false },
    ])
  })

  it("End: renaming a mapping key keeps its value and the order", () => {
    const { setField } = renderForm("end", { output_mapping: { first: "{{a.x}}", second: "{{b.y}}" } })
    fireEvent.change(screen.getAllByPlaceholderText(workflows.configKey)[0], {
      target: { value: "renamed" },
    })
    const mapping = setField.mock.calls.at(-1)?.[1] as Record<string, string>
    expect(setField.mock.calls.at(-1)?.[0]).toBe("output_mapping")
    expect(Object.entries(mapping)).toEqual([
      ["renamed", "{{a.x}}"],
      ["second", "{{b.y}}"],
    ])
  })

  it("Condition Branch: a new condition compares with ==", () => {
    const { setField } = renderForm("conditionBranch")
    fireEvent.click(screen.getByRole("button", { name: workflows.configAddCondition }))
    const [field, conditions] = setField.mock.calls.at(-1) as [string, Array<Record<string, unknown>>]
    expect(field).toBe("conditions")
    expect(conditions).toHaveLength(1)
    expect(conditions[0]).toMatchObject({ label: "", variable: "", operator: "==", value: "" })
    expect(String(conditions[0].id)).toMatch(/^cond_\d+$/)
  })

  it("MCP: the tool name field writes tool_name", () => {
    const mcp = renderForm("mcp")
    fireEvent.change(screen.getByPlaceholderText(workflows.configToolNamePlaceholder), {
      target: { value: "echo" },
    })
    expect(mcp.setField).toHaveBeenLastCalledWith("tool_name", "echo")
  })

  it("Human Review: writes the review prompt, assignee and timeout", () => {
    const { setField } = renderForm("humanIntervention")
    fireEvent.change(screen.getByPlaceholderText(workflows.configPromptMessagePlaceholder), {
      target: { value: "check the draft" },
    })
    expect(setField).toHaveBeenLastCalledWith("prompt_message", "check the draft")
    fireEvent.change(screen.getByPlaceholderText(workflows.configAssigneePlaceholder), {
      target: { value: "ada@example.com" },
    })
    expect(setField).toHaveBeenLastCalledWith("assignee", "ada@example.com")
    fireEvent.change(screen.getByDisplayValue("24"), { target: { value: "48" } })
    expect(setField).toHaveBeenLastCalledWith("timeout_hours", 48)
  })

  // A Connector step pointed at a database connector had nothing to fill in
  // but an action it does not have. It now offers the connector's operations.
  const warehouse = { id: "c-db", name: "Warehouse", type: "database", is_active: true, user_id: "u1", actions: [] }

  it("Connector: a database connector offers an operation and a SQL field for a query", async () => {
    api.connectors = [warehouse]
    const { setField } = renderForm("connector", {
      ...defaultNodeData("connector"),
      connector_id: "c-db",
      action_id: "query",
      parameters: { sql: "SELECT 1" },
    })
    expect(await screen.findByText(workflows.configSelectOperation)).toBeTruthy()
    expect(screen.queryByText(workflows.configSelectAction)).toBeNull()
    expect(screen.queryByRole("button", { name: workflows.configAddParam })).toBeNull()
    const sql = screen.getByDisplayValue("SELECT 1")
    fireEvent.change(sql, { target: { value: "SELECT id FROM orders" } })
    expect(setField).toHaveBeenLastCalledWith("parameters", { sql: "SELECT id FROM orders" })
  })

  it("Connector: describing a table asks for the table name only", async () => {
    api.connectors = [warehouse]
    const { setField } = renderForm("connector", {
      ...defaultNodeData("connector"),
      connector_id: "c-db",
      action_id: "describe_table",
      parameters: { table_name: "" },
    })
    const table = await screen.findByPlaceholderText(workflows.configTableNamePlaceholder)
    fireEvent.change(table, { target: { value: "orders" } })
    expect(setField).toHaveBeenLastCalledWith("parameters", { table_name: "orders" })
    expect(screen.queryByText(workflows.configSql)).toBeNull()
  })

  it("Connector: an API connector keeps its action and parameter fields", async () => {
    api.connectors = [{ id: "c-crm", name: "CRM", type: "api", is_active: true, user_id: "u1", actions: [] }]
    renderForm("connector", { ...defaultNodeData("connector"), connector_id: "c-crm" })
    expect(await screen.findByText(workflows.configSelectAction)).toBeTruthy()
    expect(screen.queryByText(workflows.configSelectOperation)).toBeNull()
  })

  it("Connector: adding a parameter keeps the existing ones", () => {
    const { setField } = renderForm("connector", {
      ...defaultNodeData("connector"),
      parameters: { q: "{{start_1.topic}}" },
    })
    fireEvent.click(screen.getByRole("button", { name: workflows.configAddParam }))
    expect(setField).toHaveBeenLastCalledWith("parameters", { q: "{{start_1.topic}}", "": "" })
  })

  it("HTTP Request: writes the URL, and a body only for methods that send one", () => {
    const { setField } = renderForm("httpRequest")
    fireEvent.change(screen.getByPlaceholderText(workflows.configHttpUrlPlaceholder), {
      target: { value: "https://api.example.com/items" },
    })
    expect(setField).toHaveBeenLastCalledWith("url", "https://api.example.com/items")
    expect(screen.queryByText(workflows.configHttpBody)).toBeNull()
    cleanup()

    const post = renderForm("httpRequest", { ...defaultNodeData("httpRequest"), method: "POST" })
    fireEvent.change(screen.getByPlaceholderText(shown(workflows.configHttpBodyPlaceholder)), {
      target: { value: '{"q": 1}' },
    })
    expect(post.setField).toHaveBeenLastCalledWith("body", '{"q": 1}')
  })

  it("HTTP Request: adds, edits and removes headers", () => {
    const { setField } = renderForm("httpRequest", {
      ...defaultNodeData("httpRequest"),
      headers: [{ name: "Accept", value: "text/plain" }],
    })
    fireEvent.click(screen.getByRole("button", { name: workflows.configHttpAddHeader }))
    expect(setField).toHaveBeenLastCalledWith("headers", [
      { name: "Accept", value: "text/plain" },
      { name: "", value: "" },
    ])
    fireEvent.change(screen.getByLabelText(workflows.configHttpHeaderValue), {
      target: { value: "application/json" },
    })
    expect(setField).toHaveBeenLastCalledWith("headers", [
      { name: "Accept", value: "application/json" },
    ])
    fireEvent.click(screen.getByRole("button", { name: workflows.configHttpRemoveHeader }))
    expect(setField).toHaveBeenLastCalledWith("headers", [])
  })

  it("HTTP Request: a secret header written as plain text is flagged in place", () => {
    renderForm("httpRequest", {
      ...defaultNodeData("httpRequest"),
      headers: [{ name: "Authorization", value: "Bearer abc123" }],
    })
    expect(screen.getByText(shown(workflows.configHttpSecretHeaderError))).toBeTruthy()
    expect(screen.getByLabelText(workflows.configHttpHeaderValue).getAttribute("aria-invalid")).toBe(
      "true",
    )
    cleanup()

    renderForm("httpRequest", {
      ...defaultNodeData("httpRequest"),
      headers: [
        { name: "Authorization", value: "Bearer {{env.API_TOKEN}}" },
        { name: "Accept", value: "text/plain" },
      ],
    })
    expect(screen.queryByText(shown(workflows.configHttpSecretHeaderError))).toBeNull()
    expect(isPlainTextSecret({ name: "Idempotency-Key", value: "abc" })).toBe(false)
    expect(isPlainTextSecret({ name: "X-Author", value: "abc" })).toBe(false)
    expect(isPlainTextSecret({ name: "X-Api-Key", value: "abc" })).toBe(true)
  })

  it("HTTP Request: limits are capped at the step's maximum", () => {
    const { setField } = renderForm("httpRequest")
    fireEvent.change(screen.getByPlaceholderText("30"), { target: { value: "500" } })
    expect(setField).toHaveBeenLastCalledWith("timeout_seconds", 120)
    fireEvent.change(screen.getByPlaceholderText("1024"), { target: { value: "2" } })
    expect(setField).toHaveBeenLastCalledWith("max_response_bytes", 2048)
  })

  it("Batch: writes the list, the concurrency (capped) and what a failed item does", () => {
    const { setField } = renderForm("iteration")
    fireEvent.change(screen.getByPlaceholderText(shown(workflows.configBatchItemsPlaceholder)), {
      target: { value: "{{start_1.rows}}" },
    })
    expect(setField).toHaveBeenLastCalledWith("items", "{{start_1.rows}}")
    fireEvent.change(screen.getByPlaceholderText("1"), { target: { value: "40" } })
    expect(setField).toHaveBeenLastCalledWith("concurrency", 5)
    // No step chosen yet: no step form.
    expect(screen.queryByTestId("held-step-form")).toBeNull()
  })

  it("Batch: the held step is edited with its own type's form and has no output name", () => {
    const { setField } = renderForm("iteration", {
      ...defaultNodeData("iteration"),
      step: { type: "llm", data: { prompt_template: "Summarise {{item}}" } },
    })
    const held = screen.getByTestId("held-step-form")
    const prompt = within(held).getByPlaceholderText(shown(workflows.configPromptHint))
    fireEvent.change(prompt, { target: { value: "Translate {{item}}" } })
    expect(setField).toHaveBeenLastCalledWith("step", {
      type: "llm",
      data: { prompt_template: "Translate {{item}}" },
    })
    // One output field: the Batch step's own.
    expect(screen.getAllByText(workflows.configOutputVariable)).toHaveLength(1)
    expect(within(held).queryByText(workflows.configOutputVariable)).toBeNull()
  })

  it("Batch: only steps that can be held are offered, and a new one starts from its defaults", () => {
    expect([...HELD_STEP_TYPES].sort()).toEqual(
      ["agent", "connector", "httpRequest", "knowledgeRetrieval", "llm", "mcp"].sort(),
    )
    expect(newHeldStep("httpRequest")).toEqual({
      type: "httpRequest",
      data: { method: "GET", url: "", headers: [], body: "" },
    })
  })

  it("Variable Aggregator: adds, edits and removes variables", () => {
    const { setField } = renderForm("variableAggregator", {
      ...defaultNodeData("variableAggregator"),
      sources: [{ name: "", variable: "{{llm_1.output}}" }],
    })
    fireEvent.click(screen.getByRole("button", { name: workflows.configAggregatorAddSource }))
    expect(setField).toHaveBeenLastCalledWith("sources", [
      { name: "", variable: "{{llm_1.output}}" },
      { name: "", variable: "" },
    ])
    fireEvent.change(screen.getByLabelText(shown(workflows.configAggregatorSourceVariable)), {
      target: { value: "{{llm_2.output}}" },
    })
    expect(setField).toHaveBeenLastCalledWith("sources", [{ name: "", variable: "{{llm_2.output}}" }])
    // Names are asked for in object mode only.
    expect(screen.queryByLabelText(workflows.configAggregatorSourceName)).toBeNull()
    fireEvent.click(screen.getByRole("button", { name: workflows.configAggregatorRemoveSource }))
    expect(setField).toHaveBeenLastCalledWith("sources", [])
  })

  it("Variable Aggregator: object mode flags a missing or repeated name in place", () => {
    renderForm("variableAggregator", {
      mode: "object",
      sources: [
        { name: "a", variable: "{{llm_1.output}}" },
        { name: "a", variable: "{{llm_2.output}}" },
        { name: "", variable: "{{llm_3.output}}" },
      ],
    })
    expect(screen.getAllByText(workflows.configAggregatorNameError_duplicate)).toHaveLength(2)
    expect(screen.getAllByText(workflows.configAggregatorNameError_invalid)).toHaveLength(1)
  })

  it("Text: writes the input, and shows only the fields of the chosen operation", () => {
    const { setField } = renderForm("textProcess")
    fireEvent.change(screen.getByPlaceholderText(shown(workflows.configTextInputPlaceholder)), {
      target: { value: "Dear {{start_1.name}}" },
    })
    expect(setField).toHaveBeenLastCalledWith("input", "Dear {{start_1.name}}")
    expect(screen.queryByText(workflows.configTextSeparator)).toBeNull()
    expect(screen.queryByText(workflows.configTextSearch)).toBeNull()
    expect(screen.queryByText(workflows.configTextMaxLength)).toBeNull()
    cleanup()

    const replace = renderForm("textProcess", { operation: "replace", input: "a.b" })
    fireEvent.change(screen.getByLabelText(workflows.configTextSearch), { target: { value: "." } })
    expect(replace.setField).toHaveBeenLastCalledWith("search", ".")
    fireEvent.change(screen.getByLabelText(workflows.configTextReplacement), {
      target: { value: "/" },
    })
    expect(replace.setField).toHaveBeenLastCalledWith("replacement", "/")
    cleanup()

    const split = renderForm("textProcess", { operation: "split", input: "a,b" })
    fireEvent.change(screen.getByPlaceholderText("\\n"), { target: { value: "," } })
    expect(split.setField).toHaveBeenLastCalledWith("separator", ",")
    cleanup()

    const truncate = renderForm("textProcess", { operation: "truncate", input: "abc" })
    fireEvent.change(screen.getByPlaceholderText("1000"), { target: { value: "99999999" } })
    expect(truncate.setField).toHaveBeenLastCalledWith("max_length", 1_000_000)
  })

  it("Intent: writes the text, and adds, edits and removes intents", () => {
    const { setField } = renderForm("intentClassifier", {
      ...defaultNodeData("intentClassifier"),
      intents: [{ id: "intent_1", name: "Refund", description: "" }],
    })
    fireEvent.change(screen.getByPlaceholderText(shown(workflows.configIntentQueryPlaceholder)), {
      target: { value: "{{start_1.question}}" },
    })
    expect(setField).toHaveBeenLastCalledWith("query_template", "{{start_1.question}}")
    fireEvent.click(screen.getByRole("button", { name: workflows.configIntentAdd }))
    const added = setField.mock.calls.at(-1)?.[1] as Array<{ id: string; name: string }>
    expect(added[0]).toEqual({ id: "intent_1", name: "Refund", description: "" })
    expect(added[1]).toMatchObject({ name: "", description: "" })
    expect(added[1].id).not.toBe("intent_1")
    fireEvent.change(screen.getByLabelText(workflows.configIntentDescription), {
      target: { value: "Wants money back" },
    })
    // The id stays: edges are attached to it.
    expect(setField).toHaveBeenLastCalledWith("intents", [
      { id: "intent_1", name: "Refund", description: "Wants money back" },
    ])
    fireEvent.click(screen.getByRole("button", { name: workflows.configIntentRemove }))
    expect(setField).toHaveBeenLastCalledWith("intents", [])
  })

  it("Intent: a new intent never reuses an id, and no more than the maximum can be added", () => {
    // Not a running number: removing "intent_2" and adding one must not give "intent_2" again.
    expect(newIntentId([{ id: "intent_1" }], 1000)).toBe("intent_rs")
    expect(newIntentId([{ id: "intent_rs" }], 1000)).toBe("intent_rt")
    expect(newIntentId([], 1000)).not.toBe(newIntentId([], 2000))
    renderForm("intentClassifier", {
      intents: Array.from({ length: 20 }, (_, i) => ({ id: `i${i}`, name: "n" })),
    })
    expect(
      (screen.getByRole("button", { name: workflows.configIntentAdd }) as HTMLButtonElement).disabled,
    ).toBe(true)
  })

  it("Loop: writes the rounds (capped) and holds a step like Batch does", () => {
    const { setField } = renderForm("loop", {
      ...defaultNodeData("loop"),
      step: { type: "llm", data: { prompt_template: "Improve {{previous}}" } },
    })
    fireEvent.change(screen.getByPlaceholderText("5"), { target: { value: "300" } })
    expect(setField).toHaveBeenLastCalledWith("max_iterations", 20)
    const held = screen.getByTestId("held-step-form")
    fireEvent.change(within(held).getByPlaceholderText(shown(workflows.configPromptHint)), {
      target: { value: "Shorten {{previous}}" },
    })
    expect(setField).toHaveBeenLastCalledWith("step", {
      type: "llm",
      data: { prompt_template: "Shorten {{previous}}" },
    })
    // No condition yet: nothing to fill in for one.
    expect(screen.queryByLabelText(workflows.configLoopUntilVariable)).toBeNull()
  })

  it("Loop: the stop condition writes variable, operator and value", () => {
    const { setField } = renderForm("loop", {
      ...defaultNodeData("loop"),
      until: { variable: "output", operator: "contains", value: "" },
    })
    fireEvent.change(screen.getByLabelText(workflows.configLoopUntilValue), {
      target: { value: "DONE" },
    })
    expect(setField).toHaveBeenLastCalledWith("until", {
      variable: "output",
      operator: "contains",
      value: "DONE",
    })
    fireEvent.change(screen.getByLabelText(workflows.configLoopUntilVariable), {
      target: { value: "output.done" },
    })
    expect(setField).toHaveBeenLastCalledWith("until", {
      variable: "output.done",
      operator: "contains",
      value: "",
    })
    cleanup()

    // "is empty" compares with nothing.
    renderForm("loop", { until: { variable: "output", operator: "is_empty", value: "" } })
    expect(screen.queryByLabelText(workflows.configLoopUntilValue)).toBeNull()
  })
})
