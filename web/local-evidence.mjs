import { closeSync, constants, fstatSync, openSync, readSync } from 'node:fs';

const limit = 8192;

export function readLocalEvidence(path, normalise) {
  if (!path) return undefined;
  let descriptor;
  try {
    descriptor = openSync(path, constants.O_RDONLY | constants.O_NOFOLLOW | constants.O_NONBLOCK);
    if (!fstatSync(descriptor).isFile()) return null;
    const bytes = Buffer.alloc(limit + 1);
    const size = readSync(descriptor, bytes);
    if (!size || size > limit) return null;
    return normalise(JSON.parse(bytes.subarray(0, size).toString('utf8')));
  } catch {
    return null;
  } finally {
    if (descriptor !== undefined) closeSync(descriptor);
  }
}
