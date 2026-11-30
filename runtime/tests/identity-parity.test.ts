import { execFileSync } from "node:child_process";
import { expect, test } from "vitest";
import { canonicalJson, semanticId } from "../src/identity.js";
import { repoRoot } from "../src/production-paths.js";

test("Node/Python canonical identity parity and explicit frozen-v1 mismatches", () => {
  const python = process.env.RUNTIME_TEST_PYTHON ?? "python";
  const source = `
import json
from backtest.discovery.identity import canonical_json_bytes, semantic_id
from backtest.discovery.data.v2_manifest import expected_segments, load_manifest
fixtures = [
 ('integer', {'value': 42}, True),
 ('fraction', {'value': 1.25}, True),
 ('integral-float', {'value': 1.0}, False),
 ('small-float', {'value': 1e-7}, False),
 ('negative-zero', {'value': -0.0}, False),
 ('nested-order-null-unicode', {'z': None, 'a': {'世界': ['é', '😀', 7, 0.5]}}, True),
 ('numeric-keys', {'10': 'ten', '2': 'two'}, False),
 ('unicode-key-order', {'\\ue000': 1, '😀': 2}, False),
]
fixtures += [('collector-segment-'+str(i), value, True) for i,value in enumerate(expected_segments(load_manifest(), 'parity-real-products', 1791655200000, 1791658800000))]
print(json.dumps([dict(name=name,value=value,parity=parity,canonical=canonical_json_bytes(value).decode(),identity=semantic_id('segment-job',value)) for name,value,parity in fixtures],ensure_ascii=True))
`;
  const fixtures = JSON.parse(execFileSync(python, ["-B", "-c", source], { cwd: repoRoot, encoding: "utf8" })) as
    { name: string; value: unknown; parity: boolean; canonical: string; identity: string }[];
  for (const fixture of fixtures) {
    expect(canonicalJson(fixture.value) === fixture.canonical, fixture.name).toBe(fixture.parity);
    expect(semanticId("segment-job", fixture.value) === fixture.identity, fixture.name).toBe(fixture.parity);
  }
  expect(fixtures.filter(f => f.name.startsWith("collector-segment-")).length).toBeGreaterThan(0);
  expect(canonicalJson({ present: null, absent: undefined })).toBe('{"present":null}');
  // shortcut: v1 number/key encodings differ; migrate only after the first certified 24H, never rewrite historical IDs.
  expect(fixtures.filter(f => !f.parity).map(f => f.name)).toEqual([
    "integral-float", "small-float", "negative-zero", "numeric-keys", "unicode-key-order",
  ]);
});
