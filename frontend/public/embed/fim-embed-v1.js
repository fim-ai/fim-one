/*!
 * FIM One embedded chat, bootstrap script, protocol version 1 (1.0.0).
 *
 * Puts the FIM One chat in a host page: creates the iframe, talks to it with
 * postMessage, and sizes it. It does nothing else.
 *
 *   <script src="https://fim.example.com/embed/fim-embed-v1.js"></script>
 *   <script>
 *     const chat = FimEmbed.mount({
 *       baseUrl: "https://fim.example.com",          // where FIM One is served
 *       key: "<embed key id>",                       // the key's id, not its secret
 *       getToken: () => fetch("/my-backend/fim-token").then(r => r.json()).then(r => r.token),
 *       businessRef: "HT-2026-0042",                 // optional
 *       pageContext: { fields: { status: "draft" }, text: "..." },  // optional
 *       container: "#copilot",                       // optional; without it, a floating button
 *     })
 *     chat.setPageContext({ fields: { status: "approved" } })
 *     chat.setBusinessRef("HT-2026-0043")
 *   </script>
 *
 * getToken must ask the host's own backend, which exchanges the embed key
 * secret for an embed token (POST /api/embed/token). The secret never
 * reaches the browser. Messages are accepted only from the iframe and the
 * FIM One origin, and posted only to the FIM One origin.
 */
(function () {
  "use strict"

  var PROTOCOL = 1
  var HOST_SOURCE = "fim-embed-host"
  var FRAME_SOURCE = "fim-embed"
  var PANEL_WIDTH = 380
  var PANEL_HEIGHT = 600
  var NARROW = 480

  function resolveContainer(container) {
    if (!container) return null
    if (typeof container === "string") {
      var found = document.querySelector(container)
      if (!found) throw new Error("FimEmbed: container not found: " + container)
      return found
    }
    return container
  }

  function mount(options) {
    if (!options || typeof options.baseUrl !== "string" || typeof options.key !== "string") {
      throw new Error("FimEmbed.mount: baseUrl and key are required")
    }
    if (typeof options.getToken !== "function") {
      throw new Error("FimEmbed.mount: getToken must be a function")
    }
    var base = new URL(options.baseUrl, window.location.href)
    var fimOrigin = base.origin
    var src = base.href.replace(/\/+$/, "") + "/embed/chat?key=" + encodeURIComponent(options.key)

    var state = {
      businessRef: options.businessRef || null,
      pageContext: options.pageContext || null,
      initialized: false,
      open: false,
      destroyed: false,
    }

    var iframe = document.createElement("iframe")
    iframe.src = src
    iframe.title = options.title || "FIM One"
    iframe.setAttribute("allow", "clipboard-write")
    iframe.style.border = "0"
    iframe.style.width = "100%"
    iframe.style.height = "100%"
    iframe.style.display = "block"

    var container = resolveContainer(options.container)
    var bubble = null
    var panel = null

    function sizePanel() {
      if (!panel) return
      var narrow = window.innerWidth < NARROW
      panel.style.width = narrow ? "100vw" : PANEL_WIDTH + "px"
      panel.style.height = narrow ? "100vh" : Math.min(PANEL_HEIGHT, window.innerHeight - 96) + "px"
      panel.style.right = narrow ? "0" : "24px"
      panel.style.bottom = narrow ? "0" : "88px"
      panel.style.borderRadius = narrow ? "0" : "12px"
    }

    if (container) {
      container.appendChild(iframe)
      state.open = true
    } else {
      panel = document.createElement("div")
      panel.style.position = "fixed"
      panel.style.zIndex = "2147483000"
      panel.style.overflow = "hidden"
      panel.style.boxShadow = "0 12px 32px rgba(0,0,0,.18)"
      panel.style.background = "#fff"
      panel.style.display = "none"
      panel.appendChild(iframe)
      bubble = document.createElement("button")
      bubble.type = "button"
      bubble.setAttribute("aria-label", options.buttonLabel || "Open assistant")
      bubble.textContent = options.buttonText || "AI"
      bubble.style.position = "fixed"
      bubble.style.right = "24px"
      bubble.style.bottom = "24px"
      bubble.style.width = "52px"
      bubble.style.height = "52px"
      bubble.style.borderRadius = "26px"
      bubble.style.border = "0"
      bubble.style.cursor = "pointer"
      bubble.style.zIndex = "2147483001"
      bubble.style.background = options.buttonColor || "#2563eb"
      bubble.style.color = "#fff"
      bubble.style.font = "600 15px system-ui, sans-serif"
      bubble.addEventListener("click", function () {
        state.open ? close() : open()
      })
      document.body.appendChild(panel)
      document.body.appendChild(bubble)
      sizePanel()
      window.addEventListener("resize", sizePanel)
    }

    function send(message) {
      if (state.destroyed || !iframe.contentWindow) return
      message.source = HOST_SOURCE
      message.v = PROTOCOL
      iframe.contentWindow.postMessage(message, fimOrigin)
    }

    function withToken(then) {
      Promise.resolve()
        .then(function () {
          return options.getToken()
        })
        .then(function (token) {
          if (typeof token !== "string" || !token) throw new Error("getToken returned no token")
          then(token)
        })
        .catch(function (err) {
          if (typeof options.onError === "function") options.onError(err)
          else if (window.console) window.console.warn("FimEmbed: could not get a token", err)
        })
    }

    function onMessage(event) {
      if (event.source !== iframe.contentWindow || event.origin !== fimOrigin) return
      var data = event.data
      if (!data || data.source !== FRAME_SOURCE || data.v !== PROTOCOL) return
      if (data.type === "ready") {
        // Also after the frame reloads: it starts over and asks again.
        withToken(function (token) {
          state.initialized = true
          send({
            type: "init",
            token: token,
            businessRef: state.businessRef,
            pageContext: state.pageContext,
          })
        })
      } else if (data.type === "token_request") {
        withToken(function (token) {
          send({ type: "token", token: token })
        })
      } else if (data.type === "close") {
        if (panel) close()
      }
    }
    window.addEventListener("message", onMessage)

    function open() {
      if (!panel) return
      state.open = true
      panel.style.display = "block"
    }

    function close() {
      if (!panel) return
      state.open = false
      panel.style.display = "none"
    }

    return {
      open: open,
      close: close,
      setPageContext: function (pageContext) {
        state.pageContext = pageContext || null
        if (state.initialized) send({ type: "context", pageContext: state.pageContext })
      },
      setBusinessRef: function (businessRef) {
        state.businessRef = businessRef || null
        if (state.initialized) send({ type: "business_ref", businessRef: state.businessRef })
      },
      destroy: function () {
        state.destroyed = true
        window.removeEventListener("message", onMessage)
        window.removeEventListener("resize", sizePanel)
        if (iframe.parentNode) iframe.parentNode.removeChild(iframe)
        if (panel && panel.parentNode) panel.parentNode.removeChild(panel)
        if (bubble && bubble.parentNode) bubble.parentNode.removeChild(bubble)
      },
    }
  }

  window.FimEmbed = { version: "1.0.0", protocol: PROTOCOL, mount: mount }
})()
