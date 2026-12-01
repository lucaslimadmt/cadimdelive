import { copyFile, mkdir } from "node:fs/promises";

const local = path => new URL(path, import.meta.url);
await mkdir(local("./public/brand/"), { recursive: true });
await mkdir(local("./public/assets/"), { recursive: true });
await copyFile(local("../../web/index.html"), local("./public/index.html"));
for (const name of ["favicon.svg", "logo-light.svg", "logo.svg", "peakcut-192.png", "peakcut-512.png"]) {
  await copyFile(local(`../../web/brand/${name}`), local(`./public/brand/${name}`));
}
for (const name of ["peakcut.webmanifest", "gradient-ascii.js"]) {
  await copyFile(local(`../../web/${name}`), local(`./public/assets/${name}`));
}
