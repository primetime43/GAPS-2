import { createReadStream, createWriteStream } from 'node:fs';
import { readdir } from 'node:fs/promises';
import { pipeline } from 'node:stream/promises';
import { createGzip } from 'node:zlib';

const dist = new URL('../dist/gaps-2/', import.meta.url);
const assets = (await readdir(dist)).filter(name => /\.(?:css|js)$/.test(name));
await Promise.all(assets.map(name => pipeline(
  createReadStream(new URL(name, dist)),
  createGzip(),
  createWriteStream(new URL(`${name}.gz`, dist)),
)));
