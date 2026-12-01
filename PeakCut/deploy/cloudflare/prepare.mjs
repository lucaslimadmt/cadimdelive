import { copyFile, mkdir, readFile, writeFile } from "node:fs/promises";

const local = path => new URL(path, import.meta.url);
await mkdir(local("./public/brand/"), { recursive: true });
await copyFile(local("../mobile_pilot.html"), local("./public/index.html"));
for (const size of [192, 512]) {
  const name = `peakcut-${size}.png`;
  await copyFile(local(`../../web/brand/${name}`), local(`./public/brand/${name}`));
}
const manifest = JSON.parse(await readFile(local("../../web/peakcut.webmanifest"), "utf8"));
await writeFile(local("./public/peakcut.webmanifest"), JSON.stringify({ ...manifest, id: "/", start_url: "/" }));
