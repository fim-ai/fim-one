"use client"

import { Suspense } from "react"
import { useSearchParams } from "next/navigation"

import { EmbedChat } from "@/components/embed/embed-chat"
import { embedKeyParam } from "@/lib/embed/frame-policy"

function EmbedChatPage() {
  const params = useSearchParams()
  return <EmbedChat embedKey={embedKeyParam(new URLSearchParams(params.toString()))} />
}

/** The chat a host system puts in its pages (`public/embed/fim-embed-v1.js`). */
export default function Page() {
  return (
    <Suspense>
      <EmbedChatPage />
    </Suspense>
  )
}
