// Runs only inside the per-build Windows LPAC, never in the host API.
// The normal Windows libuv child "pipe" allocator hangs in this token. Hand
// the same locked esbuild its own two app-local handles instead. This is an
// I/O adapter, not an implementation of, or a replacement for, esbuild.
import fs from "node:fs";
import net from "node:net";
import path from "node:path";
import cp from "node:child_process";
import { randomUUID } from "node:crypto";
import { createRequire, syncBuiltinESMExports } from "node:module";

const site = process.cwd();
const requireFromSite = createRequire(path.join(site, "package.json"));
const compiler = requireFromSite.resolve("@esbuild/win32-x64/esbuild.exe");
const lockedVersion = requireFromSite("esbuild/package.json").version;
const originalSpawn = cp.spawn;

async function localChannel(access) {
  const name = "\\\\.\\pipe\\LOCAL\\sapba-" + randomUUID();
  const server = net.createServer();
  const socket = new Promise((ok, fail) => {
    server.once("connection", ok);
    server.once("error", fail);
  });
  await new Promise((ok, fail) => {
    server.once("error", fail);
    server.listen(name, ok);
  });
  const fd = fs.openSync(name, access);
  try {
    const peer = await socket;
    server.close();  // no longer listening before any component is evaluated
    peer.unref();
    return {fd, peer};
  } catch (e) {
    fs.closeSync(fd);
    server.close();
    throw e;
  }
}
const channels = await Promise.all([localChannel("r"), localChannel("w")]);
let used = false;
cp.spawn = function (exe, args, options) {
  if (typeof exe !== "string" || path.resolve(exe) !== compiler) {
    return originalSpawn.apply(this, arguments);
  }
  if (used || JSON.stringify(args) !== JSON.stringify(["--service="+lockedVersion,"--ping"]) ||
      JSON.stringify(options?.stdio) !== JSON.stringify(["pipe","pipe","inherit"])) {
    throw new Error("work_frontend_compiler_transport_unsupported");
  }
  used = true;
  const [input, output] = channels;
  try {
    const child = originalSpawn.call(this, compiler, args, {...options, stdio:[input.fd,output.fd,2]});
    child.stdin = child.stdio[0] = input.peer;
    child.stdout = child.stdio[1] = output.peer;
    child.once("error", () => { input.peer.destroy(); output.peer.destroy(); });
    return child;
  } finally {
    fs.closeSync(input.fd);
    fs.closeSync(output.fd);
  }
};
syncBuiltinESMExports();
try {
  const {build} = await import("astro");
  const {default: config} = await import("./astro.config.mjs");
  await build({...config, root:site, configFile:false, vite:{
    ...config.vite, server:{...config.vite?.server, watch:null, ws:false},
    // In the sealed copy all packages are physical files, not the linked
    // modules used by the release builder. Bundle the actual React renderer
    // so its astro:react:opts import is run through Astro's real plugin.
    ssr:{...config.vite?.ssr,noExternal:["@astrojs/react"]},
    environments:{...config.vite?.environments,prerender:{...config.vite?.environments?.prerender,
      resolve:{...config.vite?.environments?.prerender?.resolve,noExternal:["@astrojs/react"]}}},
    resolve:{...config.vite?.resolve, preserveSymlinks:true}
  }}, {sync:true});
} finally {
  cp.spawn = originalSpawn;
  syncBuiltinESMExports();
  for (const c of channels) {
    if (!used) fs.closeSync(c.fd);
    c.peer.destroy();
  }
}
