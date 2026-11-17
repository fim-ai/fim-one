import type { NextConfig } from "next";
import createNextIntlPlugin from "next-intl/plugin";

const withNextIntl = createNextIntlPlugin("./src/i18n/request.ts");

const API_BACKEND = process.env.NEXT_PUBLIC_API_URL || "http://localhost:8000";

const nextConfig: NextConfig = {
  turbopack: {
    root: __dirname,
  },
  // Use separate output dir for production builds so `next build`
  // doesn't nuke the dev server's .next/ directory mid-HMR.
  // The e2e smoke passes NEXT_DIST_DIR so it never shares a directory with a
  // running dev server or a release build.
  distDir:
    process.env.NEXT_DIST_DIR ||
    (process.env.NODE_ENV === "production" ? ".next-build" : ".next"),
  // Standalone output for Docker — produces a minimal self-contained server.
  // Set NEXT_OUTPUT=standalone in Dockerfile; unset locally to keep `next start` working.
  output: process.env.NEXT_OUTPUT === "standalone" ? "standalone" : undefined,
  // Pin the tracing root. Next.js otherwise infers it by walking up for a
  // lockfile, which can escape the repo and trace an unrelated tree.
  outputFileTracingRoot: __dirname,
  // Ensure next-intl message files are included in standalone output.
  // They are read at runtime via fs.readdirSync() and cannot be statically traced.
  outputFileTracingIncludes: {
    "/*": ["./messages/**/*.json"],
  },
  allowedDevOrigins: ["192.168.9.114"],
  // Pages may be framed by this origin only. The embedded chat (/embed/*)
  // is the exception: src/middleware.ts allows the origins of its embed key.
  async headers() {
    return [
      {
        source: "/((?!embed/).*)",
        headers: [
          { key: "Content-Security-Policy", value: "frame-ancestors 'self'" },
          { key: "X-Frame-Options", value: "SAMEORIGIN" },
        ],
      },
    ]
  },
  async rewrites() {
    return [
      { source: "/api/:path*", destination: `${API_BACKEND}/api/:path*` },
      { source: "/uploads/:path*", destination: `${API_BACKEND}/uploads/:path*` },
    ];
  },
};

export default withNextIntl(nextConfig);
