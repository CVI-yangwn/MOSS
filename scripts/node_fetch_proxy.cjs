/**
 * Preload module: patch global fetch to use HTTP_PROXY via undici ProxyAgent.
 * Node.js ≥22 ships undici internally but doesn't auto-apply HTTP_PROXY to
 * global fetch. This script finds undici from node_modules or the Node internals
 * and wires the proxy into the global dispatcher.
 *
 * Usage: NODE_OPTIONS="--require /path/to/node_fetch_proxy.cjs" node ...
 */
"use strict";

const proxyUrl =
  process.env.HTTPS_PROXY ||
  process.env.https_proxy ||
  process.env.HTTP_PROXY ||
  process.env.http_proxy ||
  "";

if (!proxyUrl) {
  return;
}

function tryRequire(id) {
  try { return require(id); } catch { return null; }
}

const undici =
  tryRequire("undici") ||
  tryRequire("node:undici") ||
  tryRequire(require("path").join(process.cwd(), "node_modules/undici"));

if (undici && undici.ProxyAgent && undici.setGlobalDispatcher) {
  undici.setGlobalDispatcher(new undici.ProxyAgent(proxyUrl));
} else if (undici && undici.EnvHttpProxyAgent && undici.setGlobalDispatcher) {
  undici.setGlobalDispatcher(new undici.EnvHttpProxyAgent());
}
