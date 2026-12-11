import type { PolicyBody, AssetProps, SignAsset, SignPolicyRow } from "./types";
import { summarizePolicy, type RGBA } from "./policyLogic";

export type AssetKind = "sign" | "meter" | "feature";

export const ASSET_KINDS: { id: AssetKind; label: string; color: RGBA }[] = [
  { id: "sign", label: "Signs", color: [28, 126, 214, 240] },
  { id: "meter", label: "Meter zones", color: [112, 72, 232, 240] },
  { id: "feature", label: "Non-sign features", color: [240, 140, 0, 240] },
];

export function assetKinds(p: AssetProps): AssetKind[] {
  const k: AssetKind[] = [];
  if (p.signs.length) k.push("sign");
  if (p.meters.length) k.push("meter");
  if (p.features.length) k.push("feature");
  return k;
}

/** Display kind for coloring: sign > meter > feature. */
export function primaryKind(p: AssetProps): AssetKind {
  return assetKinds(p)[0] ?? "feature";
}

/** A human override stored as text: parse as a policy when it is JSON. */
export function parseOverride(s: string | null | undefined): PolicyBody | string | null {
  if (!s || !s.trim()) return null;
  try {
    const v = JSON.parse(s);
    if (v && typeof v === "object") {
      return (v.policy && typeof v.policy === "object" ? v.policy : v) as PolicyBody;
    }
  } catch {
    /* plain text override */
  }
  return s;
}

/** The policy that is "in effect" for a sign policy row: override first, then AI. */
export function effectivePolicy(row: SignPolicyRow): PolicyBody | string | null {
  return parseOverride(row.cds_override) ?? row.policy;
}

/** A sign has an interpreted policy when any of its rows has an AI policy or an override. */
export function hasInterpretedPolicy(sign: SignAsset): boolean {
  return sign.policies.some((row) => effectivePolicy(row) !== null);
}

/** Drop signs without an interpreted policy; the location keeps its meters and features. */
export function withoutUninterpretedSigns(p: AssetProps): AssetProps {
  const signs = p.signs.filter(hasInterpretedPolicy);
  return signs.length === p.signs.length ? p : { ...p, signs };
}

export function effectiveSummary(row: SignPolicyRow): string {
  const e = effectivePolicy(row);
  return typeof e === "string" ? e : summarizePolicy(e);
}

export function assetTooltip(p: AssetProps): string[] {
  const lines: string[] = [];
  for (const s of p.signs) {
    const head = s.sign_type_code ? `Sign ${s.sign_type_code}` : "Sign";
    if (s.policies.length === 0) lines.push(`${head}: no interpreted policy`);
    for (const row of s.policies) {
      lines.push(`${head}${row.arrow ? ` (${row.arrow})` : ""}: ${effectiveSummary(row)}`);
    }
  }
  for (const m of p.meters) lines.push(`Meter zone ${m.name} (${m.role}): ${summarizePolicy(m.policy)}`);
  for (const f of p.features) lines.push(`${f.feature_type}${f.feature_description ? ` – ${f.feature_description}` : ""}`);
  return lines;
}
