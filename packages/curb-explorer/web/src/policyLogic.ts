import type { Polygon, MultiPolygon, Feature } from "geojson";
import booleanIntersects from "@turf/boolean-intersects";
import type { Policy, PolicyBody, Rate, Rule, TimeSpan, ZoneFeature } from "./types";

export const DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"] as const;
const DAY_LABEL: Record<string, string> = {
  mon: "Mon", tue: "Tue", wed: "Wed", thu: "Thu", fri: "Fri", sat: "Sat", sun: "Sun",
};

export type RGBA = [number, number, number, number];

/* ---------- formatting ---------- */

export function formatMinutes(min: number): string {
  if (min < 60) return `${min} min`;
  if (min % 1440 === 0) return `${min / 1440} day${min === 1440 ? "" : "s"}`;
  if (min % 60 === 0) return `${min / 60} hr`;
  return `${Math.round((min / 60) * 10) / 10} hr`;
}

export function maxStayMinutes(r: Rule): number | null {
  if (r.max_stay == null) return null;
  const unit = (r.max_stay_unit || "minute").toLowerCase();
  const mult = unit.startsWith("hour") ? 60 : unit.startsWith("day") ? 1440 : 1;
  return r.max_stay * mult;
}

export function formatDays(days?: string[] | null): string {
  if (!days || days.length === 0) return "Every day";
  const idx = DAYS.map((d) => days.map((x) => x.toLowerCase()).includes(d));
  if (idx.every(Boolean)) return "Every day";
  // collapse consecutive runs, e.g. Mon–Fri
  const runs: string[] = [];
  let i = 0;
  while (i < 7) {
    if (!idx[i]) { i++; continue; }
    let j = i;
    while (j + 1 < 7 && idx[j + 1]) j++;
    runs.push(j - i >= 2 ? `${DAY_LABEL[DAYS[i]]}–${DAY_LABEL[DAYS[j]]}` : DAYS.slice(i, j + 1).map((d) => DAY_LABEL[d]).join(", "));
    i = j + 1;
  }
  return runs.join(", ") || days.join(", ");
}

export function formatTimeSpan(ts: TimeSpan): string {
  const parts = [formatDays(ts.days_of_week)];
  if (ts.time_of_day_start && ts.time_of_day_end) {
    parts.push(
      ts.time_of_day_start === "00:00" && /^(23:59|24:00)/.test(ts.time_of_day_end)
        ? "all day"
        : `${ts.time_of_day_start}–${ts.time_of_day_end}`,
    );
  }
  if (ts.designated_period) {
    parts.push(`${ts.designated_period_except ? "except " : ""}${ts.designated_period}`);
  }
  return parts.join(" · ");
}

export function formatRule(r: Rule): string {
  const bits = [r.activity ?? "unspecified"];
  const stay = maxStayMinutes(r);
  if (stay != null) bits.push(`max ${formatMinutes(stay)}`);
  if (r.user_classes?.length) bits.push(`for ${r.user_classes.join(", ")}`);
  if (r.user_classes_except?.length) bits.push(`except ${r.user_classes_except.join(", ")}`);
  return bits.join(" · ");
}

export function formatRate(r: Rate): string {
  const head =
    r.rate != null ? `${r.rate}${r.rate_unit ? ` / ${r.rate_unit}` : ""}` : "rate";
  return r.rate_unit_period ? `${head} (${r.rate_unit_period})` : head;
}

/** One-line summary of a policy body, used where there is no stored description. */
export function summarizePolicy(p: PolicyBody | null | undefined): string {
  if (!p) return "No policy";
  const rules = (p.rules ?? []).map(formatRule).join("; ") || "No rules";
  const spans = (p.time_spans ?? []).map(formatTimeSpan).join("; ");
  return spans ? `${rules} — ${spans}` : rules;
}

export function policyText(p: Policy): string {
  return p.description?.trim() || summarizePolicy(p);
}

/* ---------- policy / zone derivations ---------- */

/** Lowest `priority` number first, nulls last. */
export function sortByPriority(ps: Policy[]): Policy[] {
  return [...ps].sort(
    (a, b) => (a.priority ?? Infinity) - (b.priority ?? Infinity),
  );
}

export interface ZoneInfo {
  id: string;
  feature: ZoneFeature;
  policies: Policy[]; // sorted by priority
  primary: Policy | null;
  primaryActivity: string;
}

export function buildZoneInfos(
  zones: ZoneFeature[],
  policies: Record<string, Policy>,
): ZoneInfo[] {
  return zones.map((feature) => {
    const ps = sortByPriority(
      (feature.properties.curb_policy_ids ?? []).map((id) => policies[id]).filter(Boolean),
    );
    const primary = ps[0] ?? null;
    return {
      id: feature.properties.curb_zone_id,
      feature,
      policies: ps,
      primary,
      primaryActivity: primary?.rules?.find((r) => r.activity)?.activity ?? "none",
    };
  });
}

export function policyActiveAt(p: PolicyBody, day: string, time: string): boolean {
  const spans = p.time_spans ?? [];
  if (spans.length === 0) return true;
  return spans.some((ts) => {
    if (day && ts.days_of_week?.length && !ts.days_of_week.map((d) => d.toLowerCase()).includes(day)) {
      return false;
    }
    if (time && ts.time_of_day_start && ts.time_of_day_end) {
      const s = ts.time_of_day_start, e = ts.time_of_day_end;
      return s <= e ? time >= s && time <= e : time >= s || time <= e; // overnight spans
    }
    return true;
  });
}

export function policyIsPaid(p: Policy): boolean {
  return (p.rates ?? []).length > 0;
}

export function allActivities(infos: ZoneInfo[]): string[] {
  const s = new Set<string>();
  infos.forEach((z) => z.policies.forEach((p) => p.rules?.forEach((r) => r.activity && s.add(r.activity))));
  return [...s].sort();
}

export function allUserClasses(infos: ZoneInfo[]): string[] {
  const s = new Set<string>();
  infos.forEach((z) =>
    z.policies.forEach((p) =>
      p.rules?.forEach((r) => {
        r.user_classes?.forEach((c) => s.add(c));
        r.user_classes_except?.forEach((c) => s.add(c));
      }),
    ),
  );
  return [...s].sort();
}

/* ---------- filtering ---------- */

export interface Filters {
  activities: string[];
  userClasses: string[];
  day: string; // "" = any
  time: string; // "" = any, HH:MM
  maxStay: number | null; // minutes; zone must have a max stay <= this
  paid: "any" | "paid" | "free";
  presence: "any" | "none" | "some"; // zones without / with policies
}

export const EMPTY_FILTERS: Filters = {
  activities: [], userClasses: [], day: "", time: "", maxStay: null, paid: "any", presence: "any",
};

export function filtersActive(f: Filters, hasArea: boolean): boolean {
  return hasArea || JSON.stringify(f) !== JSON.stringify(EMPTY_FILTERS);
}

export function zoneMatches(z: ZoneInfo, f: Filters): boolean {
  if (f.presence === "none" && z.policies.length > 0) return false;
  if (f.presence === "some" && z.policies.length === 0) return false;
  const timed = f.day || f.time;
  // Policies that are in force at the requested day/time
  const ps = timed ? z.policies.filter((p) => policyActiveAt(p, f.day, f.time)) : z.policies;
  if (timed && ps.length === 0 && z.policies.length > 0) return false;

  if (f.activities.length) {
    const ok = ps.some((p) => p.rules?.some((r) => r.activity && f.activities.includes(r.activity)));
    if (!ok) return false;
  }
  if (f.userClasses.length) {
    const ok = ps.some((p) =>
      p.rules?.some((r) =>
        [...(r.user_classes ?? []), ...(r.user_classes_except ?? [])].some((c) => f.userClasses.includes(c)),
      ),
    );
    if (!ok) return false;
  }
  if (f.maxStay != null) {
    const limit = f.maxStay;
    const ok = ps.some((p) =>
      p.rules?.some((r) => {
        const m = maxStayMinutes(r);
        return m != null && m <= limit;
      }),
    );
    if (!ok) return false;
  }
  if (f.paid !== "any") {
    const paid = ps.some(policyIsPaid);
    if ((f.paid === "paid") !== paid) return false;
  }
  return true;
}

export type AreaFeature = Feature<Polygon | MultiPolygon>;

export function zonesInArea(infos: ZoneInfo[], area: AreaFeature[]): Set<string> {
  const out = new Set<string>();
  for (const z of infos) {
    if (area.some((a) => booleanIntersects(z.feature, a))) out.add(z.id);
  }
  return out;
}

/* ---------- coloring ---------- */

export type ColorMode = "activity" | "policy_color" | "priority" | "max_stay" | "paid" | "policy_count" | "street_side";

export const COLOR_MODES: { id: ColorMode; label: string }[] = [
  { id: "activity", label: "Primary activity" },
  { id: "policy_color", label: "Policy color" },
  { id: "priority", label: "Priority" },
  { id: "max_stay", label: "Max stay" },
  { id: "paid", label: "Paid / free" },
  { id: "policy_count", label: "Number of policies" },
  { id: "street_side", label: "Street side" },
];

export interface LegendItem { label: string; color: RGBA }

const hex = (h: string): RGBA => [
  parseInt(h.slice(1, 3), 16), parseInt(h.slice(3, 5), 16), parseInt(h.slice(5, 7), 16), 235,
];
const NEUTRAL: RGBA = [140, 146, 156, 210];

const ACTIVITY_COLORS: Record<string, string> = {
  parking: "#2f9e44",
  "no parking": "#e03131",
  loading: "#1c7ed6",
  "no loading": "#f08c00",
  standing: "#7048e8",
  "no standing": "#c2255c",
  stopping: "#0c8599",
  "no stopping": "#7b1113",
  travel: "#495057",
  "no travel": "#212529",
};
const FALLBACK = ["#e8590c", "#5c940d", "#1098ad", "#862e9c", "#a61e4d", "#364fc7", "#b08968"];

const colorCache = new Map<string, RGBA>();
let ctx2d: CanvasRenderingContext2D | null = null;

/** Parse any CSS color string (names, hex) into RGBA via a 1px canvas. */
export function cssColor(c: string | null | undefined): RGBA | null {
  if (!c) return null;
  const hit = colorCache.get(c);
  if (hit) return hit;
  if (!ctx2d) {
    const cv = document.createElement("canvas");
    cv.width = cv.height = 1;
    ctx2d = cv.getContext("2d", { willReadFrequently: true });
  }
  if (!ctx2d) return null;
  ctx2d.clearRect(0, 0, 1, 1);
  ctx2d.fillStyle = "#010203"; // sentinel to detect invalid colors
  ctx2d.fillStyle = c;
  ctx2d.fillRect(0, 0, 1, 1);
  const d = ctx2d.getImageData(0, 0, 1, 1).data;
  const out: RGBA = [d[0], d[1], d[2], 235];
  if (d[0] === 1 && d[1] === 2 && d[2] === 3 && c.toLowerCase() !== "#010203") return null;
  colorCache.set(c, out);
  return out;
}

export function rgbaCss(c: RGBA, alpha = 1): string {
  return `rgba(${c[0]},${c[1]},${c[2]},${alpha})`;
}

const STAY_BINS: { label: string; max: number; color: string }[] = [
  { label: "≤ 15 min", max: 15, color: "#d9480f" },
  { label: "≤ 30 min", max: 30, color: "#f08c00" },
  { label: "≤ 1 hr", max: 60, color: "#d8b400" },
  { label: "≤ 2 hr", max: 120, color: "#74b816" },
  { label: "> 2 hr", max: Infinity, color: "#2b8a3e" },
];

function minStay(z: ZoneInfo): number | null {
  let best: number | null = null;
  for (const p of z.policies) {
    for (const r of p.rules ?? []) {
      const m = maxStayMinutes(r);
      if (m != null && (best == null || m < best)) best = m;
    }
  }
  return best;
}

export interface Colorizer {
  colorOf: (z: ZoneInfo) => RGBA;
  legend: LegendItem[];
}

export function buildColorizer(mode: ColorMode, infos: ZoneInfo[]): Colorizer {
  const none: LegendItem = { label: "None / unknown", color: NEUTRAL };

  if (mode === "activity") {
    const seen = new Map<string, RGBA>();
    let fb = 0;
    const colorFor = (a: string): RGBA => {
      if (a === "none") return NEUTRAL;
      let c = seen.get(a);
      if (!c) {
        c = hex(ACTIVITY_COLORS[a.toLowerCase()] ?? FALLBACK[fb++ % FALLBACK.length]);
        seen.set(a, c);
      }
      return c;
    };
    const present = [...new Set(infos.map((z) => z.primaryActivity))].sort();
    present.forEach(colorFor);
    return {
      colorOf: (z) => colorFor(z.primaryActivity),
      legend: present.map((a) => ({ label: a === "none" ? none.label : a, color: colorFor(a) })),
    };
  }

  if (mode === "policy_color") {
    const colorOf = (z: ZoneInfo) => cssColor(z.primary?.policy_color?.primary_color) ?? NEUTRAL;
    const labels = new Map<string, RGBA>();
    infos.forEach((z) => {
      const name = z.primary?.policy_color?.primary_color;
      const c = cssColor(name);
      if (name && c) labels.set(name, c);
    });
    const legend = [...labels].map(([label, color]) => ({ label, color }));
    legend.push(none);
    return { colorOf, legend };
  }

  if (mode === "priority") {
    const vals = infos.map((z) => z.primary?.priority).filter((v): v is number => v != null);
    const lo = Math.min(...vals), hi = Math.max(...vals);
    const ramp = (t: number): RGBA => {
      // high priority (low number) = dark, low priority = light
      const a = [8, 48, 107], b = [198, 219, 239];
      return [0, 1, 2].map((i) => Math.round(a[i] + (b[i] - a[i]) * t)).concat(235) as RGBA;
    };
    const colorOf = (z: ZoneInfo) => {
      const p = z.primary?.priority;
      if (p == null) return NEUTRAL;
      return ramp(hi === lo ? 0 : (p - lo) / (hi - lo));
    };
    const legend: LegendItem[] = vals.length
      ? [
          { label: `${lo} (highest priority)`, color: ramp(0) },
          { label: `${hi} (lowest priority)`, color: ramp(1) },
        ]
      : [];
    legend.push(none);
    return { colorOf, legend };
  }

  if (mode === "max_stay") {
    const colorOf = (z: ZoneInfo) => {
      const m = minStay(z);
      if (m == null) return NEUTRAL;
      return hex(STAY_BINS.find((b) => m <= b.max)!.color);
    };
    return {
      colorOf,
      legend: [...STAY_BINS.map((b) => ({ label: b.label, color: hex(b.color) })), { label: "No limit", color: NEUTRAL }],
    };
  }

  if (mode === "paid") {
    const paid = hex("#1c7ed6"), free = hex("#2f9e44");
    return {
      colorOf: (z) => (z.policies.length === 0 ? NEUTRAL : z.policies.some(policyIsPaid) ? paid : free),
      legend: [
        { label: "Paid", color: paid },
        { label: "No rate", color: free },
        { label: "No policies", color: NEUTRAL },
      ],
    };
  }

  if (mode === "policy_count") {
    const bins: { label: string; test: (n: number) => boolean; color: RGBA }[] = [
      { label: "0 (no policy)", test: (n) => n === 0, color: hex("#e03131") },
      { label: "1", test: (n) => n === 1, color: hex("#a5d8ff") },
      { label: "2", test: (n) => n === 2, color: hex("#4dabf7") },
      { label: "3", test: (n) => n === 3, color: hex("#1c7ed6") },
      { label: "4+", test: (n) => n >= 4, color: hex("#0b3d91") },
    ];
    return {
      colorOf: (z) => bins.find((b) => b.test(z.policies.length))!.color,
      legend: bins.map((b) => ({ label: b.label, color: b.color })),
    };
  }

  // street_side
  const sides = [...new Set(infos.map((z) => z.feature.properties.street_side).filter(Boolean))] as string[];
  sides.sort();
  const map = new Map(sides.map((s, i) => [s, hex(FALLBACK[i % FALLBACK.length])]));
  return {
    colorOf: (z) => map.get(z.feature.properties.street_side ?? "") ?? NEUTRAL,
    legend: [...sides.map((s) => ({ label: s, color: map.get(s)! })), none],
  };
}
