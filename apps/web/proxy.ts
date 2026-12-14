import { randomBytes } from "node:crypto";
import { NextResponse } from "next/server";
import type { NextRequest } from "next/server";

// Maps a client's custom domain to its portal. When a request arrives on a
// verified custom domain, it is rewritten to that client's /portal/[slug] route
// so the browser URL stays on the client's own domain. Requests on the primary
// domain resolve to nothing and pass through untouched.

const BACKEND_URL = process.env.BACKEND_INTERNAL_URL || "http://api:8000";
const apiUrl = process.env.NEXT_PUBLIC_API_URL;
const apiOrigin = apiUrl && /^https?:\/\//i.test(apiUrl) ? ` ${new URL(apiUrl).origin}` : "";
const CACHE_TTL_MS = 60_000;

type Resolution = { slug: string | null; expires: number };
const cache = new Map<string, Resolution>();

async function resolveSlug(host: string): Promise<string | null> {
  const cached = cache.get(host);
  if (cached && cached.expires > Date.now()) return cached.slug;
  let slug: string | null = null;
  try {
    const res = await fetch(`${BACKEND_URL}/api/public/portal-domain?domain=${encodeURIComponent(host)}`, {
      headers: { accept: "application/json" },
    });
    if (res.ok) slug = ((await res.json()) as { portal_slug?: string }).portal_slug ?? null;
  } catch {
    slug = null;
  }
  cache.set(host, { slug, expires: Date.now() + CACHE_TTL_MS });
  return slug;
}

export async function proxy(request: NextRequest) {
  const rawHost = request.headers.get("x-forwarded-host") || request.headers.get("host") || "";
  const host = rawHost.split(":")[0].trim().toLowerCase();
  const { pathname } = request.nextUrl;
  // Already inside a portal route (e.g. reached via the primary domain).
  const slug = host && host !== "localhost" && host !== "127.0.0.1" && !pathname.startsWith("/portal/")
    ? await resolveSlug(host)
    : null;
  const isWidget = !slug && /^\/widget\/[^/]+\/?$/.test(pathname);
  const isDevelopment = process.env.NODE_ENV === "development";
  const nonce = randomBytes(16).toString("base64");
  const policy = [
    "default-src 'self'",
    `script-src 'self' 'nonce-${nonce}' 'strict-dynamic'${isDevelopment ? " 'unsafe-eval'" : ""}`,
    `style-src 'self' 'nonce-${nonce}'`,
    "style-src-attr 'unsafe-inline'",
    `img-src 'self' data: blob:${isWidget ? apiOrigin : ` https:${apiOrigin}`}`,
    `media-src 'self' blob:${isWidget ? apiOrigin : ` https:${apiOrigin}`}`,
    `connect-src 'self'${apiOrigin}${isWidget ? "" : " https://api.github.com"}`,
    "object-src 'none'",
    "base-uri 'none'",
    "form-action 'self'",
    "frame-src 'none'",
    `frame-ancestors ${isWidget ? "*" : "'none'"}`,
  ].join("; ");
  const headers = new Headers(request.headers);
  headers.set("x-nonce", nonce);
  headers.set("Content-Security-Policy", policy);
  const requestOptions = { request: { headers } };

  let response;
  if (slug) {
    // The section (`/reports`, `/inbox/<conversation>`) follows the slug.
    const url = request.nextUrl.clone();
    url.pathname = `/portal/${slug}${pathname === "/" ? "" : pathname}`;
    response = NextResponse.rewrite(url, requestOptions);
  } else {
    response = NextResponse.next(requestOptions);
  }
  response.headers.set("Content-Security-Policy", policy);
  if (!isWidget) response.headers.set("X-Frame-Options", "DENY");
  if (!isDevelopment) response.headers.set("Strict-Transport-Security", "max-age=31536000");
  return response;
}

export const config = {
  // Skip known assets, since catch-all page routes can contain dots.
  matcher: ["/((?!api(?:/|$)|_next/|brand/|(?:favicon\\.ico|icon\\.png|apple-icon\\.png|widget\\.js)$).*)"],
};
