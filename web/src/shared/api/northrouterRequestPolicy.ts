/**
 * NorthRouter build: the dashboard is served from `dashboard.northrouter.ca`
 * while the API lives on `api.northrouter.ca`. Every management request
 * therefore goes to that origin with `credentials: "include"`, so the HttpOnly
 * session cookie minted at sign-in rides along. The two hosts share the
 * registrable domain `northrouter.ca`, so the cookie is same-SITE (Strict
 * still admits it) while being cross-origin; the gateway must list this page's
 * origin in `cors_allow_origins` for both CORS and the CSRF origin check.
 *
 * Stands in for `overlayRequestPolicy` via a Vite `resolve.alias` entry keyed
 * on the exact `@/...` specifier (the seam rule: the base module is never
 * edited, so upstream syncs stay clean).
 */

import { type RequestPolicy } from "@/shared/api/requestPolicy"

const API_ORIGIN = "https://api.northrouter.ca"

export async function prepareRequests(): Promise<void> {}

export function requestPolicy(): RequestPolicy {
  return { origin: API_ORIGIN, credentials: "include" }
}
