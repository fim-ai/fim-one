import { expect, test, type Page, type Request } from "@playwright/test"

import {
  STUB,
  canvasNodes,
  createWorkflow,
  fetchBlueprint,
  nodeOfType,
  openConfig,
  paletteItem,
  seed,
  signIn,
  stubRequests,
  type Seed,
} from "./helpers"

/**
 * The HTTP Request, Text, Batch, Loop, Intent and Variable Aggregator
 * steps: shown on the canvas, edited in their settings forms, saved, and
 * run against the stubs (the model echoes its prompt; the HTTP target is
 * the stub's /connector/echo).
 */

const edge = (id: string, source: string, target: string, sourceHandle = "source") => ({
  id,
  source,
  target,
  sourceHandle,
  targetHandle: "target",
})

const BLUEPRINT = {
  schema_version: 2,
  nodes: [
    {
      id: "start_1",
      type: "start",
      position: { x: 0, y: 300 },
      data: { variables: [{ name: "topic", type: "string", required: false }] },
    },
    {
      id: "http_1",
      type: "httpRequest",
      position: { x: 260, y: 300 },
      data: {
        method: "GET",
        url: `${STUB}/connector/echo?topic={{start_1.topic}}`,
        headers: [],
        output_variable: "http_result",
      },
    },
    {
      id: "split_1",
      type: "textProcess",
      position: { x: 520, y: 300 },
      data: {
        operation: "split",
        input: "{{start_1.topic}},tea",
        separator: ",",
        output_variable: "parts",
      },
    },
    {
      id: "batch_1",
      type: "iteration",
      position: { x: 780, y: 300 },
      data: {
        items: "{{split_1.parts}}",
        concurrency: 2,
        on_item_error: "stop",
        step: { type: "llm", data: { prompt_template: "Describe {{item}}" } },
        output_variable: "batch_result",
      },
    },
    {
      id: "loop_1",
      type: "loop",
      position: { x: 1040, y: 300 },
      data: {
        max_iterations: 2,
        until: null,
        step: { type: "llm", data: { prompt_template: "Round {{index}} {{previous}}" } },
        output_variable: "loop_result",
      },
    },
    {
      id: "intent_1",
      type: "intentClassifier",
      position: { x: 1300, y: 300 },
      data: {
        query_template: "{{start_1.topic}}",
        intents: [
          { id: "refund", name: "Refund", description: "Wants money back" },
          { id: "ship", name: "Shipping", description: "Asks where the parcel is" },
        ],
        output_variable: "intent",
      },
    },
    {
      id: "refund_1",
      type: "textProcess",
      position: { x: 1560, y: 200 },
      data: { operation: "template", input: "took the refund path", output_variable: "text" },
    },
    {
      id: "other_1",
      type: "textProcess",
      position: { x: 1560, y: 400 },
      data: { operation: "template", input: "took the other path", output_variable: "text" },
    },
    {
      id: "agg_1",
      type: "variableAggregator",
      position: { x: 1820, y: 300 },
      data: {
        mode: "first",
        sources: [
          { name: "", variable: "{{refund_1.text}}" },
          { name: "", variable: "{{other_1.text}}" },
        ],
        output_variable: "aggregated",
      },
    },
    {
      id: "end_1",
      type: "end",
      position: { x: 2080, y: 300 },
      data: {
        output_mapping: {
          status: "{{http_1.status_code}}",
          batch: "{{batch_1.batch_result}}",
          loop: "{{loop_1.loop_result}}",
          path: "{{agg_1.aggregated}}",
        },
      },
    },
  ],
  edges: [
    edge("e1", "start_1", "http_1"),
    edge("e2", "http_1", "split_1"),
    edge("e3", "split_1", "batch_1"),
    edge("e4", "batch_1", "loop_1"),
    edge("e5", "loop_1", "intent_1"),
    edge("e6", "intent_1", "refund_1", "intent-refund"),
    edge("e7", "intent_1", "other_1", "source-default"),
    edge("e8", "refund_1", "agg_1"),
    edge("e9", "other_1", "agg_1"),
    edge("e10", "agg_1", "end_1"),
  ],
  viewport: { x: 0, y: 0, zoom: 1 },
}

const NEW_TYPES = [
  "httpRequest",
  "textProcess",
  "iteration",
  "loop",
  "intentClassifier",
  "variableAggregator",
] as const

let seeded: Seed

test.describe.configure({ mode: "serial" })

test.beforeAll(async ({ request }) => {
  seeded = await seed(request)
})

test.beforeEach(async ({ page }) => {
  await signIn(page, seeded.session)
})

const isSaveRequest = (req: Request): boolean =>
  req.method() === "PUT" && /\/api\/workflows\/[^/]+$/.test(new URL(req.url()).pathname)

/** Click Save and wait for the save that click caused. */
async function saveWorkflow(page: Page): Promise<void> {
  const button = page.getByRole("button", { name: "Save", exact: true })
  await expect(button).toBeEnabled()
  const issued: Request[] = []
  const record = (req: Request) => {
    if (isSaveRequest(req)) issued.push(req)
  }
  page.on("request", record)
  try {
    await button.click()
    await expect.poll(() => issued.length, { message: "the click issued a save" }).toBeGreaterThan(0)
    await expect(button).toBeEnabled()
    const response = await issued[issued.length - 1].response()
    expect(response?.status()).toBe(200)
    await expect(page.getByText("Unsaved changes")).toHaveCount(0)
  } finally {
    page.off("request", record)
  }
}

test("the new steps are edited in the editor, saved, and run", async ({ page, request }) => {
  const workflowId = await createWorkflow(request, seeded.session, "New steps", BLUEPRINT)
  await page.goto(`/workflows/${workflowId}`)
  await expect(canvasNodes(page)).toHaveCount(BLUEPRINT.nodes.length)

  await test.step("the palette offers the new steps and the canvas shows them", async () => {
    for (const type of NEW_TYPES) await expect(paletteItem(page, type)).toBeVisible()
    await expect(nodeOfType(page, "httpRequest")).toContainText("HTTP Request")
    await expect(nodeOfType(page, "httpRequest")).toContainText("GET")
    await expect(nodeOfType(page, "iteration")).toContainText("Batch")
    await expect(nodeOfType(page, "loop")).toContainText("Loop")
    await expect(nodeOfType(page, "variableAggregator")).toContainText("Variable Aggregator")
    await expect(nodeOfType(page, "textProcess")).toHaveCount(3)
    // One outlet per intent, and one for a text that fits none.
    const intent = nodeOfType(page, "intentClassifier")
    await expect(intent).toContainText("Refund")
    await expect(intent).toContainText("Shipping")
    await expect(intent).toContainText("Other")
    await expect(intent.locator(".react-flow__handle.source")).toHaveCount(3)
  })

  await test.step("HTTP Request: a secret header is flagged until it refers to a variable", async () => {
    const panel = await openConfig(page, "httpRequest")
    await expect(panel.getByPlaceholder("https://api.example.com/items")).toHaveValue(
      `${STUB}/connector/echo?topic={{start_1.topic}}`,
    )
    await panel.getByRole("button", { name: "Add header" }).click()
    await panel.getByLabel("Name", { exact: true }).fill("Authorization")
    await panel.getByLabel("Value", { exact: true }).fill("Bearer abc123")
    await expect(panel.getByText(/This header carries a secret/)).toBeVisible()
    await panel.getByLabel("Value", { exact: true }).fill("Bearer {{start_1.topic}}")
    await expect(panel.getByText(/This header carries a secret/)).toHaveCount(0)
  })

  await test.step("Batch: the held step has its own form, and the concurrency is capped", async () => {
    const panel = await openConfig(page, "iteration")
    await expect(panel.getByTestId("held-step-type")).toContainText("LLM")
    const held = panel.getByTestId("held-step-form")
    await expect(held.getByPlaceholder(/for variable interpolation$/)).toHaveValue(
      "Describe {{item}}",
    )
    await panel.getByPlaceholder("1", { exact: true }).fill("9")
    await expect(panel.getByPlaceholder("1", { exact: true })).toHaveValue("5")
  })

  await test.step("Loop: a stop condition can be chosen", async () => {
    const panel = await openConfig(page, "loop")
    await panel.getByTestId("loop-until-operator").click()
    await page.getByRole("option", { name: "contains", exact: true }).click()
    await panel.getByLabel("Value", { exact: true }).fill("NEVER_IN_A_REPLY")
  })

  await test.step("save, and what was edited is what is stored", async () => {
    await saveWorkflow(page)
    const saved = await fetchBlueprint(request, seeded.session, workflowId)
    const byId = Object.fromEntries(saved.nodes.map((n) => [n.id, n.data]))
    expect(byId.http_1.headers).toEqual([
      { name: "Authorization", value: "Bearer {{start_1.topic}}" },
    ])
    expect(byId.batch_1).toMatchObject({
      concurrency: 5,
      step: { type: "llm", data: { prompt_template: "Describe {{item}}" } },
    })
    expect(byId.loop_1.until).toEqual({
      variable: "output",
      operator: "contains",
      value: "NEVER_IN_A_REPLY",
    })
    expect(saved.edges).toHaveLength(BLUEPRINT.edges.length)
  })

  await test.step("a secret header written as plain text is refused by the server", async () => {
    const response = await request.put(
      `${process.env.E2E_API_URL ?? "http://127.0.0.1:8765"}/api/workflows/${workflowId}`,
      {
        headers: { Authorization: `Bearer ${seeded.session.accessToken}` },
        data: {
          blueprint: {
            ...BLUEPRINT,
            nodes: BLUEPRINT.nodes.map((node) =>
              node.id === "http_1"
                ? {
                    ...node,
                    data: { ...node.data, headers: [{ name: "X-Api-Key", value: "abc123" }] },
                  }
                : node,
            ),
          },
        },
      },
    )
    expect(response.status()).toBe(422)
    const body = JSON.stringify(await response.json())
    expect(body).toContain("http_1")
    expect(body).toContain("nodes.1.data.headers.0.value")
  })

  const echoCallsBefore = (await stubRequests(request)).filter(
    (r) => r.path === "/connector/echo",
  ).length

  await test.step("run and read the result", async () => {
    await page.getByRole("button", { name: "Run", exact: true }).click()
    const runPanel = page.getByTestId("run-panel")
    await expect(runPanel).toBeVisible()
    await runPanel.getByRole("textbox").first().fill("otters")
    await runPanel.getByRole("button", { name: "Start Run" }).click()

    await expect(runPanel.getByText("Completed").first()).toBeVisible({ timeout: 60_000 })
    await expect(runPanel.getByText("Failed")).toHaveCount(0)
    // HTTP Request reached the stub.
    await expect(runPanel).toContainText("200")
    // Batch ran the held LLM step once per part of "otters,tea".
    await expect(runPanel).toContainText("STUB_REPLY Describe otters")
    await expect(runPanel).toContainText("STUB_REPLY Describe tea")
    // Loop: the second round was given the first round's output.
    await expect(runPanel).toContainText("STUB_REPLY Round 1 STUB_REPLY Round 0")
    // Intent: the stub names no intent, so the run left by Other, and the
    // aggregator took that path's text.
    await expect(runPanel).toContainText("took the other path")
    await expect(runPanel).not.toContainText("took the refund path")
  })

  await test.step("the HTTP target and the model were the stubs", async () => {
    const calls = await stubRequests(request)
    expect(calls.filter((r) => r.path === "/connector/echo").length).toBe(echoCallsBefore + 1)
    const prompts = calls.filter((r) => r.path === "/v1/chat/completions").map((r) => r.lastUser)
    expect(prompts).toContain("Describe otters")
    expect(prompts).toContain("Describe tea")
    expect(prompts.some((p) => p?.startsWith("Text to classify:"))).toBe(true)
  })
})
