import { compareExact, parsePrice, parseSize, type ExactDecimal } from "./decimal";
import type { PreparedLevel } from "./prepared-frame";
import { L2Error, type ExactL2Level } from "./types";

interface Block { levels: StoredLevel[] }
interface StoredLevel { price: ExactDecimal; level: ExactL2Level; owner: Block }
type UndoEntry =
  | { kind: "insert"; stored: StoredLevel }
  | { kind: "update"; stored: StoredLevel; level: ExactL2Level }
  | { kind: "delete"; stored: StoredLevel };

export interface BookSideJournal {
  apply(level: ExactL2Level): void;
  applyPrepared(level: PreparedLevel): void;
  rollback(): void;
  commit(): void;
}

export interface BookSideProfile {
  decimalParseNs: bigint;
  mapLookupNs: bigint;
  journalCreationNs: bigint;
  updateExistingNs: bigint;
  structuralMutationNs: bigint;
}

export interface BookSide {
  readonly size: number;
  apply(level: ExactL2Level, snapshot: boolean): void;
  beginJournal(profile?: BookSideProfile): BookSideJournal;
  lookup(priceText: string): ExactL2Level | null;
  best(descending: boolean): ExactL2Level | null;
  topN(descending: boolean, n: number): ExactL2Level[];
  ordered(descending: boolean): ExactL2Level[];
}

const blockCapacity = 64;
const mergeThreshold = blockCapacity / 4;

export class ExactBookSide implements BookSide {
  private readonly blocks: Block[] = [];
  private readonly byPrice = new Map<string, StoredLevel>();
  private count = 0;

  get size(): number { return this.count; }
  apply(level: ExactL2Level, snapshot: boolean): void { this.applyLevel(level, snapshot); }

  beginJournal(profile?: BookSideProfile): BookSideJournal {
    const entries: UndoEntry[] = [];
    let active = true;
    return {
      apply: (level) => {
        if (!active) throw new Error("Book-side journal is closed");
        this.applyLevel(level, false, entries, profile);
      },
      applyPrepared: (level) => {
        if (!active) throw new Error("Book-side journal is closed");
        this.applyPreparedLevel(level, false, entries, profile);
      },
      rollback: () => {
        if (!active) return;
        for (let index = entries.length - 1; index >= 0; index -= 1) {
          const entry = entries[index];
          if (entry.kind === "update") entry.stored.level = entry.level;
          else if (entry.kind === "insert") this.deleteStored(entry.stored);
          else this.insertStored(entry.stored);
        }
        active = false;
      },
      commit: () => { entries.length = 0; active = false; }
    };
  }

  lookup(priceText: string): ExactL2Level | null {
    const stored = this.byPrice.get(parsePrice(priceText).canonicalText);
    return stored ? { ...stored.level } : null;
  }

  best(descending: boolean): ExactL2Level | null {
    if (!this.blocks.length) return null;
    const block = descending ? this.blocks.at(-1)! : this.blocks[0];
    const stored = descending ? block.levels.at(-1) : block.levels[0];
    return stored ? { ...stored.level } : null;
  }

  applyPrepared(level: PreparedLevel, snapshot: boolean): void { this.applyPreparedLevel(level, snapshot); }

  topN(descending: boolean, n: number): ExactL2Level[] {
    if (!Number.isSafeInteger(n) || n < 0) throw new RangeError("n must be a non-negative safe integer");
    if (n === 0) return [];
    if (n >= this.count) return this.ordered(descending);
    const result: ExactL2Level[] = [];
    if (descending) {
      for (let block = this.blocks.length - 1; block >= 0 && result.length < n; block -= 1) {
        for (let index = this.blocks[block].levels.length - 1; index >= 0 && result.length < n; index -= 1) result.push({ ...this.blocks[block].levels[index].level });
      }
    } else {
      for (const block of this.blocks) {
        for (const stored of block.levels) {
          result.push({ ...stored.level });
          if (result.length === n) return result;
        }
      }
    }
    return result;
  }

  ordered(descending: boolean): ExactL2Level[] {
    const result: ExactL2Level[] = [];
    if (descending) {
      for (let block = this.blocks.length - 1; block >= 0; block -= 1) {
        for (let index = this.blocks[block].levels.length - 1; index >= 0; index -= 1) result.push({ ...this.blocks[block].levels[index].level });
      }
    } else {
      for (const block of this.blocks) for (const stored of block.levels) result.push({ ...stored.level });
    }
    return result;
  }

  private applyLevel(level: ExactL2Level, snapshot: boolean, journal?: UndoEntry[], profile?: BookSideProfile): void {
    let started = profile ? process.hrtime.bigint() : 0n;
    const parsedPrice = parsePrice(level.priceText), parsedSize = parseSize(level.sizeText);
    if (profile) profile.decimalParseNs += process.hrtime.bigint() - started;
    this.applyPreparedLevel({ sourceLevel: level, sourcePriceText: level.priceText, sourceSizeText: level.sizeText,
      parsedPrice, parsedSize, canonicalPriceKey: parsedPrice.canonicalText }, snapshot, journal, profile);
  }

  private applyPreparedLevel(prepared: PreparedLevel, snapshot: boolean, journal?: UndoEntry[], profile?: BookSideProfile): void {
    const { sourceLevel: level, parsedPrice: price, parsedSize: size, canonicalPriceKey } = prepared;
    let started = profile ? process.hrtime.bigint() : 0n;
    if (snapshot && size.coefficient === 0n) throw new L2Error("INVALID_SIZE", "Snapshot levels must be non-zero");
    started = profile ? process.hrtime.bigint() : 0n;
    const existing = this.byPrice.get(canonicalPriceKey);
    if (profile) profile.mapLookupNs += process.hrtime.bigint() - started;
    if (size.coefficient === 0n) {
      if (!existing) return;
      started = profile ? process.hrtime.bigint() : 0n;
      journal?.push({ kind: "delete", stored: existing });
      if (profile) profile.journalCreationNs += process.hrtime.bigint() - started;
      started = profile ? process.hrtime.bigint() : 0n;
      this.deleteStored(existing);
      if (profile) profile.structuralMutationNs += process.hrtime.bigint() - started;
    } else if (existing) {
      started = profile ? process.hrtime.bigint() : 0n;
      journal?.push({ kind: "update", stored: existing, level: existing.level });
      if (profile) profile.journalCreationNs += process.hrtime.bigint() - started;
      started = profile ? process.hrtime.bigint() : 0n;
      existing.level = copyLevel(level);
      if (profile) profile.updateExistingNs += process.hrtime.bigint() - started;
    } else {
      const stored = { price, level: copyLevel(level), owner: null! };
      started = profile ? process.hrtime.bigint() : 0n;
      journal?.push({ kind: "insert", stored });
      if (profile) profile.journalCreationNs += process.hrtime.bigint() - started;
      started = profile ? process.hrtime.bigint() : 0n;
      this.insertStored(stored);
      if (profile) profile.structuralMutationNs += process.hrtime.bigint() - started;
    }
  }

  bestExactPrice(descending: boolean): ExactDecimal | null {
    if (!this.blocks.length) return null;
    const block = descending ? this.blocks.at(-1)! : this.blocks[0];
    return (descending ? block.levels.at(-1) : block.levels[0])?.price ?? null;
  }

  private insertStored(stored: StoredLevel): void {
    if (!this.blocks.length) this.blocks.push({ levels: [] });
    const blockIndex = Math.min(this.findBlock(stored.price), this.blocks.length - 1), block = this.blocks[blockIndex];
    block.levels.splice(search(block.levels, stored.price), 0, stored);
    stored.owner = block;
    this.byPrice.set(stored.price.canonicalText, stored);
    this.count += 1;
    if (block.levels.length > blockCapacity) this.split(blockIndex);
  }

  private deleteStored(stored: StoredLevel): void {
    const block = stored.owner, blockIndex = this.findBlock(stored.price), index = block.levels.indexOf(stored);
    if (index < 0) return;
    block.levels.splice(index, 1);
    this.byPrice.delete(stored.price.canonicalText);
    this.count -= 1;
    if (!block.levels.length && this.blocks.length > 1) this.blocks.splice(blockIndex, 1);
    else if (block.levels.length < mergeThreshold) this.merge(blockIndex);
  }

  private findBlock(price: ExactDecimal): number {
    let low = 0, high = this.blocks.length;
    while (low < high) {
      const middle = (low + high) >>> 1, last = this.blocks[middle].levels.at(-1);
      if (last && compareExact(last.price, price) < 0) low = middle + 1; else high = middle;
    }
    return low;
  }

  private split(index: number): void {
    const left = this.blocks[index], right: Block = { levels: left.levels.splice(left.levels.length >>> 1) };
    for (const stored of right.levels) stored.owner = right;
    this.blocks.splice(index + 1, 0, right);
  }

  private merge(index: number): void {
    const leftIndex = index > 0 ? index - 1 : index, rightIndex = index > 0 ? index : index + 1;
    const left = this.blocks[leftIndex], right = this.blocks[rightIndex];
    if (!right || left === right || left.levels.length + right.levels.length > blockCapacity) return;
    left.levels.push(...right.levels);
    for (const stored of right.levels) stored.owner = left;
    this.blocks.splice(rightIndex, 1);
  }
}

function search(levels: readonly StoredLevel[], price: ExactDecimal): number {
  let low = 0, high = levels.length;
  while (low < high) {
    const middle = (low + high) >>> 1;
    if (compareExact(levels[middle].price, price) < 0) low = middle + 1; else high = middle;
  }
  return low;
}

function copyLevel(level: ExactL2Level): ExactL2Level {
  return { priceText: level.priceText, sizeText: level.sizeText };
}
