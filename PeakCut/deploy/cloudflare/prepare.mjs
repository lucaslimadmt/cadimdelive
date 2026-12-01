import { copyFile, mkdir, readFile, writeFile } from "node:fs/promises";

const local = path => new URL(path, import.meta.url);
await mkdir(local("./public/brand/"), { recursive: true });
await mkdir(local("./public/assets/"), { recursive: true });
let html = await readFile(local("../../web/index.html"), "utf8");
if (!html.includes('rel="manifest"')) {
  html = html.replace("</head>", '<link rel="manifest" href="/assets/peakcut.webmanifest">\n'
    + '<link rel="apple-touch-icon" href="/brand/peakcut-192.png">\n</head>');
}
if (!html.includes("function modalUsageCard(")) {
  const meter = await readFile(local("./mobile-meter.js"), "utf8");
  const anchor = 'put(box, `<div class="tiles">';
  if (!html.includes(anchor)) throw new Error("PeakCut overview markup changed; cannot attach its mobile meter");
  html = html.replace("function drawOverview() {", () => meter + "\nfunction drawOverview() {")
    .replace(anchor, () => 'put(box, `${modalUsageCard(o.modal_usage)}<div class="tiles">');
}
await writeFile(local("./public/index.html"), html);
for (const name of ["favicon.svg", "logo-light.svg", "logo.svg", "peakcut-192.png", "peakcut-512.png"]) {
  await copyFile(local(`../../web/brand/${name}`), local(`./public/brand/${name}`));
}
for (const name of ["peakcut.webmanifest", "gradient-ascii.js"]) {
  await copyFile(local(`../../web/${name}`), local(`./public/assets/${name}`));
}
