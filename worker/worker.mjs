// build-logs.nixkeeper.com: failed Hydra builds' whole logs, from the R2
// bucket LOGS, where digest-builds' runs put them (nixkeeper_hydra/archive.py):
//
//   GET /                 what this is, and a box to open a package's logs
//   GET /<attr>/          a package's logs, newest first (?json for tools)
//   GET /<attr>/<log>     a log, as text
//   PUT, DELETE /<attr>/<log>   only with "Authorization: Bearer UPLOAD_TOKEN"
//
// A log is stored gzipped and sent as stored, so a request costs next to no
// CPU time (10 ms each on Cloudflare's free plan).

// Hydra's job names without the system, and <finished>-<system>-<build>.log:
// as archive.path makes them.
const ATTR = /^(?!.*\.\.)[A-Za-z0-9_+'-][A-Za-z0-9_.+'-]{0,199}$/;
const LOG = /^\d{4}-\d\d-\d\dT\d{4}-([a-z0-9_]+-[a-z0-9_]+)-(\d+)\.log$/;
const MAX_UPLOAD = 20 * 1024 * 1024;
// How long a package's list may be old: listing a bucket is R2's costlier
// kind of request.
const LIST_SECONDS = 600;

const SECURITY = {
  "x-content-type-options": "nosniff",
  "content-security-policy":
    "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; " +
    "frame-ancestors 'none'; base-uri 'none'",
  "referrer-policy": "no-referrer",
};
const PUBLIC = { ...SECURITY, "access-control-allow-origin": "*" };

const text = (body, status = 200, headers = {}) =>
  new Response(body, {
    status,
    headers: {
      ...PUBLIC,
      "content-type": "text/plain; charset=utf-8",
      ...headers,
    },
  });

const escape = (s) =>
  String(s).replace(/[&<>"']/g, (c) => `&#${c.charCodeAt(0)};`);

const page = (title, body, headers = {}) =>
  new Response(
    `<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>${escape(title)}</title>
<style>
:root { color-scheme: light dark; }
body { font: 16px/1.5 system-ui, sans-serif; max-width: 60rem; margin: 2rem auto; padding: 0 1rem; }
table { border-collapse: collapse; }
th, td { text-align: left; padding: .25rem 1.5rem .25rem 0; }
</style>
</head>
<body>
${body}
</body>
</html>
`,
    { headers: { ...PUBLIC, "content-type": "text/html; charset=utf-8", ...headers } },
  );

/** Whether the request carries the token, in a time that doesn't tell how
 * much of it was right. */
async function allowed(request, token) {
  if (!token) return false;
  const given = request.headers.get("authorization") ?? "";
  const hash = async (s) =>
    new Uint8Array(await crypto.subtle.digest("SHA-256", new TextEncoder().encode(s)));
  const [a, b] = await Promise.all([hash(given), hash(`Bearer ${token}`)]);
  return a.reduce((differ, byte, i) => differ | (byte ^ b[i]), 0) === 0;
}

async function write(request, env, key) {
  if (!(await allowed(request, env.UPLOAD_TOKEN))) return text("Not allowed.\n", 401);
  if (!key) return text("Not a log's path.\n", 400);
  if (request.method === "DELETE") {
    await env.LOGS.delete(key);
    return text("Deleted.\n");
  }
  const size = Number(request.headers.get("content-length"));
  if (!size) return text("No content-length.\n", 411);
  if (size > MAX_UPLOAD) return text("Too large.\n", 413);
  const reason = request.headers.get("x-log-reason") ?? "";
  const bytes = request.headers.get("x-log-bytes") ?? "";
  if (!/^[A-Za-z][A-Za-z0-9]{0,39}$/.test(reason) || !/^\d{1,15}$/.test(bytes)) {
    return text("Wrong x-log-reason or x-log-bytes.\n", 400);
  }
  await env.LOGS.put(key, request.body, { customMetadata: { reason, bytes } });
  return text("Kept.\n", 201);
}

async function log(request, env, key) {
  const headers = {
    "cache-control": "public, max-age=86400",
    vary: "accept-encoding",
  };
  if (request.method === "HEAD") {
    return (await env.LOGS.head(key)) ? text(null, 200, headers) : text(null, 404);
  }
  const found = await env.LOGS.get(key);
  if (!found) return text("No such log: they're kept for 90 days.\n", 404);
  // What the reader itself accepts: Cloudflare rewrites the header.
  const accepts =
    request.cf?.clientAcceptEncoding ?? request.headers.get("accept-encoding") ?? "";
  if (!/\bgzip\b/.test(accepts)) {
    return text(found.body.pipeThrough(new DecompressionStream("gzip")), 200, headers);
  }
  return new Response(found.body, {
    encodeBody: "manual", // already gzipped
    headers: {
      ...PUBLIC,
      ...headers,
      "content-type": "text/plain; charset=utf-8",
      "content-encoding": "gzip",
    },
  });
}

/** A package's logs, newest first (their names start with when the build
 * finished). */
async function logsOf(env, attr) {
  const found = [];
  let cursor;
  do {
    const part = await env.LOGS.list({
      prefix: `${attr}/`,
      include: ["customMetadata"],
      cursor,
    });
    for (const { key, customMetadata } of part.objects) {
      const name = key.slice(attr.length + 1);
      const [, system, build] = name.match(LOG) ?? [];
      if (!build) continue;
      found.push({
        name,
        finished: `${name.slice(0, 13)}:${name.slice(13, 15)}Z`,
        system,
        build: Number(build),
        reason: customMetadata?.reason ?? "",
        bytes: Number(customMetadata?.bytes ?? 0),
      });
    }
    cursor = part.truncated ? part.cursor : undefined;
  } while (cursor);
  return found.sort((a, b) => (a.name < b.name ? 1 : -1));
}

const size = (bytes) =>
  bytes < 1e6 ? `${Math.ceil(bytes / 1e3)} kB` : `${(bytes / 1e6).toFixed(1)} MB`;

async function list(env, attr, json) {
  const logs = await logsOf(env, attr);
  const headers = { "cache-control": `public, max-age=${LIST_SECONDS}` };
  if (json) {
    return new Response(JSON.stringify({ attr, logs }) + "\n", {
      headers: { ...PUBLIC, ...headers, "content-type": "application/json" },
    });
  }
  const rows = logs.map(
    (l) => `<tr><td><a href="${escape(l.name)}">${l.finished.replace("T", " ").replace("Z", " UTC")}</a></td>
<td>${l.system}</td><td>${escape(l.reason)}</td><td>${size(l.bytes)}</td>
<td><a href="https://hydra.nixos.org/build/${l.build}">${l.build}</a></td></tr>`,
  );
  const table = `<table>
<tr><th>Finished</th><th>System</th><th>Reason</th><th>Size</th><th>On Hydra</th></tr>
${rows.join("\n")}
</table>`;
  return page(
    `${attr}: build logs`,
    `<h1>${escape(attr)}</h1>
${logs.length ? table : "<p>No failed build's log is kept for this package.</p>"}
<p><a href="/">All packages</a></p>`,
    headers,
  );
}

const HOME = `<h1>Build logs</h1>
<p>The whole logs of the nixpkgs builds (master) that failed on
<a href="https://hydra.nixos.org/jobset/nixpkgs/unstable">Hydra</a>, kept by
<a href="https://nixkeeper.com/">nixkeeper</a>.</p>
<form><label>Package: <input name="package" placeholder="python313Packages.foo" required></label>
<button>Open its logs</button></form>
<p>For tools: <code>/&lt;package&gt;/?json</code> lists a package's logs, and
<a href="https://raw.githubusercontent.com/nixkeeper/digest-builds/data/data/build-logs.json.gz">build-logs.json.gz</a>
every log kept.
<a href="https://github.com/nixkeeper/digest-builds#readme">How it works</a>.</p>`;

async function read(request, env, context, url, parts) {
  if (url.pathname === "/") {
    const attr = url.searchParams.get("package")?.trim();
    if (attr === undefined) return page("Build logs", HOME);
    if (!ATTR.test(attr)) return text("Not a package's name.\n", 404);
    return Response.redirect(`${url.origin}/${encodeURIComponent(attr)}/`, 302);
  }
  if (url.pathname === "/robots.txt") return text("User-agent: *\nDisallow: /\n");
  const [attr, name] = parts;
  if (parts.length > 2 || !ATTR.test(attr)) return text("Not found.\n", 404);
  if (name === undefined) {
    return Response.redirect(`${url.origin}/${encodeURIComponent(attr)}/`, 302);
  }
  if (name !== "") {
    return LOG.test(name) ? log(request, env, `${attr}/${name}`) : text("Not found.\n", 404);
  }
  const json = url.searchParams.has("json");
  const key = `${url.origin}/${encodeURIComponent(attr)}/${json ? "?json" : ""}`;
  const cached = await caches.default.match(key);
  if (cached) return cached;
  const made = await list(env, attr, json);
  context.waitUntil(caches.default.put(key, made.clone()));
  return made;
}

export default {
  async fetch(request, env, context) {
    const url = new URL(request.url);
    let parts;
    try {
      parts = url.pathname.slice(1).split("/").map(decodeURIComponent);
    } catch {
      return text("Not found.\n", 404);
    }
    switch (request.method) {
      case "GET":
      case "HEAD":
        return read(request, env, context, url, parts);
      case "PUT":
      case "DELETE": {
        const ok = parts.length === 2 && ATTR.test(parts[0]) && LOG.test(parts[1]);
        return write(request, env, ok ? parts.join("/") : null);
      }
      default:
        return text("Not allowed.\n", 405, { allow: "GET, HEAD, PUT, DELETE" });
    }
  },
};
