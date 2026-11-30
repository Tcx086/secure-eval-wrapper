import { readFile, stat } from 'node:fs/promises';
import { isAbsolute, relative, resolve, sep } from 'node:path';

export function whitelistedPath(root, ...segments) {
  if (segments.some(segment => typeof segment !== 'string' || isAbsolute(segment))) {
    throw new Error('PATH_OUTSIDE_STATE_ROOT');
  }
  const base = resolve(root);
  const target = resolve(base, ...segments);
  const rel = relative(base, target);
  if (rel === '..' || rel.startsWith(`..${sep}`) || isAbsolute(rel)) {
    throw new Error('PATH_OUTSIDE_STATE_ROOT');
  }
  return target;
}

export async function readJson(root, ...segments) {
  let path;
  try {
    path = whitelistedPath(root, ...segments);
    const [text, metadata] = await Promise.all([readFile(path, 'utf8'), stat(path)]);
    return {
      available: true,
      data: JSON.parse(text),
      path,
      mtime: metadata.mtime.toISOString(),
      size: metadata.size,
      error: null
    };
  } catch (error) {
    return {
      available: false,
      data: null,
      path: path ?? null,
      mtime: null,
      size: null,
      error: error instanceof Error ? error.message : String(error)
    };
  }
}
