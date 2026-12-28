import { createHash } from "node:crypto";
import { readdirSync, readFileSync } from "node:fs";
import react from "@vitejs/plugin-react";
import { defineConfig, type Plugin } from "vite";

const offline: Plugin = {
  name: "demo-csp",
  apply: "build",
  transformIndexHtml(html) {
    // Allow only the tiny theme initializer already in index.html.
    const theme = html.match(/<script>([\s\S]+?)<\/script>/)![1];
    const hash = createHash("sha256").update(theme).digest("base64");
    const policy = `default-src 'none'; script-src 'self' 'sha256-${hash}'; style-src 'self' 'unsafe-inline'; font-src 'self'; img-src 'self' blob: data:; media-src blob:; base-uri 'none'; form-action 'none'`;
    return html.replace("<head>", `<head>\n    <meta http-equiv="Content-Security-Policy" content="${policy}" />`);
  },
  // The licenses of the libraries in the build have to go along with it.
  generateBundle() {
    const folders = new Set<string>();
    for (const id of this.getModuleIds()) {
      const folder = id.replace(/^\0/, "").match(/^.*\/node_modules\/(?:@[^/]+\/)?[^/]+/)?.[0];
      if (folder) folders.add(folder);
    }
    const source = [...folders].sort().map(folder => {
      const { name, version, license } = JSON.parse(readFileSync(`${folder}/package.json`, "utf8"));
      const file = readdirSync(folder).find(entry => /^licen[cs]e/i.test(entry));
      return `${name} ${version} (${license})\n\n${file ? readFileSync(`${folder}/${file}`, "utf8").trim() : ""}`;
    }).join("\n\n----\n\n");
    this.emitFile({ type: "asset", fileName: "licenses.txt", source });
  },
};

export default defineConfig(({ mode }) => {
  const demo = mode === "demo";
  return {
    plugins: [react(), demo && offline],
    base: demo ? "./" : "/",
    server: {
      proxy: demo ? undefined : {
        "/api": "http://127.0.0.1:8000",
        "/auth": "http://127.0.0.1:8000",
      },
    },
    build: {
      outDir: demo ? "dist-demo" : "dist",
      emptyOutDir: true,
    },
  };
});
