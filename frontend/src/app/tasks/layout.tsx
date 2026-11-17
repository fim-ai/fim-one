import { getTranslations } from "next-intl/server"

export async function generateMetadata() {
  const t = await getTranslations("tasks")
  return { title: t("title") }
}

export default function Layout({ children }: { children: React.ReactNode }) {
  return children
}
