/**
 * SteamNest edge proxy.
 *
 * Static files come from the `frontend/` assets binding. API paths are
 * forwarded to the FastAPI backend configured in the BACKEND_URL secret.
 * The browser only ever talks to the Worker origin, so the backend URL
 * (including the temporary tunnel path secret) stays server-side.
 */

// Exact API endpoints that have no frontend page of the same name.
const API_EXACT = new Set(["/features", "/docs", "/openapi.json", "/health"]);
// API namespaces. Match only deeper paths: `/admin` itself is admin.html.
const API_PREFIXES = ["/auth", "/steam", "/admin", "/system", "/avatars"];

function isApiPath(pathname) {
  if (API_EXACT.has(pathname)) {
    return true;
  }
  return API_PREFIXES.some((prefix) => pathname.startsWith(prefix + "/"));
}

function jsonError(status, detail) {
  return new Response(JSON.stringify({ detail }), {
    status,
    headers: { "Content-Type": "application/json; charset=utf-8" },
  });
}

export default {
  async fetch(request, env) {
    const url = new URL(request.url);

    // frontend/ 只保留管理后台，根路径跳转过去；用户端由独立项目提供。
    if (url.pathname === "/") {
      return Response.redirect(new URL("/admin.html", url).toString(), 302);
    }

    if (!isApiPath(url.pathname)) {
      return env.ASSETS.fetch(request);
    }

    const backend = (env.BACKEND_URL || "").trim().replace(/\/+$/, "");
    if (!backend) {
      return jsonError(503, "BACKEND_URL is not configured");
    }

    let target;
    try {
      target = new URL(backend + url.pathname + url.search);
    } catch {
      return jsonError(503, "BACKEND_URL is invalid");
    }

    const headers = new Headers(request.headers);
    // Let fetch set the Host header for the tunnel origin.
    headers.delete("host");

    try {
      const upstream = await fetch(target, {
        method: request.method,
        headers,
        body:
          request.method === "GET" || request.method === "HEAD"
            ? undefined
            : request.body,
        redirect: "manual",
      });

      // Pass status and headers through untouched; FastAPI already sends CORS
      // headers, and for same-origin requests the browser does not need them.
      const hasNoBody = upstream.status === 204 || upstream.status === 304;
      return new Response(hasNoBody ? null : upstream.body, {
        status: upstream.status,
        statusText: upstream.statusText,
        headers: upstream.headers,
      });
    } catch {
      return jsonError(502, "Backend is unreachable");
    }
  },
};
