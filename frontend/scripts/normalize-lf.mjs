import { readFileSync, writeFileSync, existsSync } from "node:fs";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";

const here = dirname(fileURLToPath(import.meta.url));
const webDir = resolve(here, "../../web");

for (const name of ["index.html", "app.js", "style.css"]) {
  const target = resolve(webDir, name);
  if (!existsSync(target)) continue;
  const raw = readFileSync(target);
  if (!raw.includes("\r\n")) continue;
  const normalized = Buffer.from(raw.toString("utf8").replaceAll("\r\n", "\n"), "utf8");
  writeFileSync(target, normalized);
}
