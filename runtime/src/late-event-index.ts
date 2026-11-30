import { createReadStream, existsSync, mkdirSync } from 'node:fs';
import path from 'node:path';
import { DatabaseSync, type StatementSync } from 'node:sqlite';

// Exact membership is disk-backed; only late observations touch it. One transaction per persist.
export class LateEventIndex {
  private database: DatabaseSync | null = null;
  private insert: StatementSync | null = null;
  constructor(readonly file: string) {}

  add(identity: string): boolean {
    this.open();
    return this.insert!.run(identity).changes === 1;
  }

  beginMigration(): void { this.open(); this.database!.exec('DELETE FROM late_events'); }

  checkpoint(): number {
    if (!this.database && !existsSync(this.file)) return 0;
    this.open();
    const checkpoint = Number(this.database!.prepare('SELECT coalesce(max(id), 0) AS n FROM late_events').get()!.n);
    this.database!.exec('COMMIT'); this.close();
    return checkpoint;
  }

  restore(checkpoint: number): void {
    if (!Number.isSafeInteger(checkpoint) || checkpoint < 0) throw new Error('invalid late-event checkpoint');
    if (!existsSync(this.file)) {
      if (checkpoint) throw new Error('late-event identity index is missing');
      return;
    }
    this.open();
    const max = Number(this.database!.prepare('SELECT coalesce(max(id), 0) AS n FROM late_events').get()!.n);
    if (max < checkpoint) { this.close(); throw new Error('late-event identity checkpoint is missing'); }
    // JSON is the committed diagnostic boundary. Discard IDs committed just before a failed JSON write.
    this.database!.prepare('DELETE FROM late_events WHERE id > ?').run(checkpoint);
    this.database!.exec('COMMIT'); this.close();
  }

  close(): void { this.database?.close(); this.database = null; this.insert = null; }

  private open(): void {
    if (this.database) return;
    mkdirSync(path.dirname(this.file), { recursive: true });
    this.database = new DatabaseSync(this.file);
    this.database.exec('PRAGMA cache_size=-256; PRAGMA mmap_size=0; PRAGMA temp_store=FILE; PRAGMA synchronous=FULL;');
    this.database.exec('CREATE TABLE IF NOT EXISTS late_events (id INTEGER PRIMARY KEY, identity TEXT NOT NULL UNIQUE); BEGIN IMMEDIATE;');
    this.insert = this.database.prepare('INSERT OR IGNORE INTO late_events(identity) VALUES (?)');
  }
}

// Legacy watermarks contain a single potentially huge JSON array of fixed-format hashes.
// Stream that array into SQLite, retaining only the ordinary document and one hash token.
export async function readWatermarkDocument<T>(file: string, legacyId: (id: string) => void): Promise<T> {
  let document = '', token = '', inIds = false, finishedIds = false, afterComma = false;
  const maxDocumentBytes = 4 * 1024 * 1024;
  for await (const chunk of createReadStream(file, { encoding: 'utf8', highWaterMark: 64 * 1024 })) {
    let text = String(chunk);
    if (!inIds && !finishedIds) {
      document += text;
      const match = /"diagnostic_event_ids"\s*:\s*\[/u.exec(document);
      if (!match) {
        if (Buffer.byteLength(document) > maxDocumentBytes) throw new Error('watermark document exceeds bounded envelope');
        continue;
      }
      const end = match.index + match[0].length;
      text = document.slice(end); document = document.slice(0, end); inIds = true;
    }
    if (inIds) {
      let consumed = 0;
      for (; consumed < text.length; consumed++) {
        const char = text[consumed]!;
        if (char === ',' || char === ']') {
          if (token.trim()) {
            const id: unknown = JSON.parse(token);
            if (typeof id !== 'string' || !/^event-order-diagnostic:[a-f0-9]{64}$/u.test(id)) throw new Error('invalid legacy late-event identity');
            legacyId(id);
          } else if (char === ',' || afterComma) throw new Error('invalid legacy late-event array');
          afterComma = char === ',';
          token = '';
          if (char === ']') { document += ']'; inIds = false; finishedIds = true; consumed++; break; }
        } else {
          token += char;
          if (token.length > 128) throw new Error('oversized legacy late-event identity');
        }
      }
      text = text.slice(consumed);
    }
    document += text;
    if (Buffer.byteLength(document) > maxDocumentBytes) throw new Error('watermark document exceeds bounded envelope');
  }
  if (inIds) throw new Error('incomplete legacy late-event array');
  return JSON.parse(document) as T;
}
