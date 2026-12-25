// worker.mjs, with a bucket and a cache in memory: node --test worker/test.mjs
import assert from "node:assert/strict";
import { beforeEach, test } from "node:test";
import { gunzipSync, gzipSync } from "node:zlib";

import worker from "./worker.mjs";

const SITE = "https://build-logs.nixkeeper.com";
const LOG = "hello/2026-11-11T1556-x86_64-linux-352346093.log";
const TOKEN = { authorization: "Bearer secret" };
const BODY = gzipSync("error: <b>hash mismatch</b>\n");

class Bucket {
  objects = new Map();
  lists = 0;
  async put(key, body, { customMetadata }) {
    const bytes = Buffer.from(await new Response(body).arrayBuffer());
    this.objects.set(key, { bytes, customMetadata });
  }
  async get(key) {
    const found = this.objects.get(key);
    return found ? { body: new Blob([found.bytes]).stream() } : null;
  }
  async head(key) {
    return this.objects.get(key) ?? null;
  }
  async delete(key) {
    this.objects.delete(key);
  }
  // One object a page, as a long list comes.
  async list({ prefix, cursor = 0 }) {
    this.lists += 1;
    const all = [...this.objects].filter(([key]) => key.startsWith(prefix));
    const objects = all
      .slice(cursor, cursor + 1)
      .map(([key, { customMetadata }]) => ({ key, customMetadata }));
    const truncated = cursor + 1 < all.length;
    return { objects, truncated, cursor: truncated ? cursor + 1 : undefined };
  }
}

let env;
beforeEach(() => {
  const cache = new Map();
  globalThis.caches = {
    default: {
      match: async (key) => cache.get(key)?.clone(),
      put: async (key, response) => void cache.set(key, response),
    },
  };
  env = { LOGS: new Bucket(), UPLOAD_TOKEN: "secret" };
});

const ask = (path, { accepts = "gzip, br", ...init } = {}) => {
  const request = new Request(SITE + path, init);
  Object.defineProperty(request, "cf", { value: { clientAcceptEncoding: accepts } });
  return worker.fetch(request, env, { waitUntil() {} });
};
const put = (path = LOG, headers = {}) =>
  ask(`/${path}`, {
    method: "PUT",
    body: BODY,
    headers: {
      ...TOKEN,
      "content-length": String(BODY.length),
      "x-log-reason": "hash",
      "x-log-bytes": "28",
      ...headers,
    },
  });

test("a log is kept and read as it was", async () => {
  assert.equal((await put()).status, 201);
  const packed = await ask(`/${LOG}`);
  assert.equal(packed.headers.get("content-encoding"), "gzip");
  assert.match(packed.headers.get("content-type"), /^text\/plain/);
  assert.equal(packed.headers.get("x-content-type-options"), "nosniff");
  const bytes = Buffer.from(await packed.arrayBuffer());
  assert.equal(gunzipSync(bytes).toString(), "error: <b>hash mismatch</b>\n");
  // A reader that doesn't take gzip (Python's urllib).
  const plain = await ask(`/${LOG}`, { accepts: "identity" });
  assert.equal(plain.headers.get("content-encoding"), null);
  assert.equal(await plain.text(), "error: <b>hash mismatch</b>\n");
  assert.equal((await ask(`/${LOG}`, { method: "HEAD" })).status, 200);
});

test("only the token writes", async () => {
  for (const authorization of ["", "Bearer ", "Bearer secre", "secret"]) {
    assert.equal((await put(LOG, { authorization })).status, 401, authorization);
  }
  env.UPLOAD_TOKEN = undefined; // not set yet
  assert.equal((await put(LOG, { authorization: "Bearer undefined" })).status, 401);
  assert.equal((await put(LOG, { authorization: "Bearer " })).status, 401);
  assert.equal((await ask(`/${LOG}`, { method: "DELETE" })).status, 401);
  assert.equal(env.LOGS.objects.size, 0);
});

test("only logs, in a package's folder, of a size", async () => {
  for (const path of ["x.log", "hello/index.html", `a/${LOG}`, `a..b/${LOG.slice(6)}`]) {
    assert.equal((await put(path)).status, 400, path);
  }
  assert.equal((await put(LOG, { "content-length": "99999999" })).status, 413);
  assert.equal((await put(LOG, { "x-log-reason": "<b>" })).status, 400);
  assert.equal((await put(LOG, { "x-log-reason": "4flit" })).status, 400);
  assert.equal((await put(LOG, { "x-log-reason": "flit4" })).status, 201);
  assert.equal((await put(LOG, { "x-log-bytes": "" })).status, 400);
  assert.equal((await ask("/", { method: "POST" })).status, 405);
});

test("deleted", async () => {
  await put();
  const gone = await ask(`/${LOG}`, { method: "DELETE", headers: TOKEN });
  assert.equal(gone.status, 200);
  assert.equal((await ask(`/${LOG}`)).status, 404);
  assert.equal((await ask(`/${LOG}`, { method: "HEAD" })).status, 404);
});

test("a package's logs, newest first, listed once a while", async () => {
  await put();
  await put("hello/2026-12-01T0009-aarch64-darwin-400.log");
  await put("hello-go/2026-12-01T0009-aarch64-darwin-401.log");
  const { attr, logs } = await (await ask("/hello/?json")).json();
  assert.equal(attr, "hello");
  assert.deepEqual(
    logs.map((l) => l.build),
    [400, 352346093],
  );
  assert.deepEqual(logs[1], {
    name: "2026-11-11T1556-x86_64-linux-352346093.log",
    finished: "2026-11-11T15:56Z",
    system: "x86_64-linux",
    build: 352346093,
    reason: "hash",
    bytes: 28,
  });
  const html = await (await ask("/hello/")).text();
  assert.ok(html.includes('<a href="2026-12-01T0009-aarch64-darwin-400.log">'));
  const before = env.LOGS.lists;
  await ask("/hello/");
  assert.equal(env.LOGS.lists, before);
  assert.match(await (await ask("/nothing/")).text(), /No failed build's log/);
});

test("names with + and '", async () => {
  await put(`${encodeURIComponent("a+b'c")}/${LOG.slice(6)}`);
  assert.ok(env.LOGS.objects.has(`a+b'c/${LOG.slice(6)}`));
  assert.equal((await ask(`/a%2Bb'c/${LOG.slice(6)}`)).status, 200);
  assert.ok((await (await ask("/a+b'c/")).text()).includes("<h1>a+b&#39;c</h1>"));
});

test("the ways in", async () => {
  assert.match(await (await ask("/")).text(), /<h1>Build logs<\/h1>/);
  const opened = await ask("/?package=+hello+");
  assert.equal(opened.headers.get("location"), `${SITE}/hello/`);
  assert.equal((await ask("/hello")).headers.get("location"), `${SITE}/hello/`);
  assert.match(await (await ask("/robots.txt")).text(), /Disallow: \//);
  for (const path of ["/?package=//evil.example", "/%", "/%2Fetc/", "/a/b/c", "/hello/x"]) {
    assert.equal((await ask(path)).status, 404, path);
  }
});
