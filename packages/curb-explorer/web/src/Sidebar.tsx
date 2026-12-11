import { useRef, useState } from "react";
import { BASEMAP_OPTIONS, type BasemapId } from "./basemaps";
import { ASSET_KINDS, type AssetKind } from "./assetLogic";
import {
  COLOR_MODES, DAYS, rgbaCss,
  type AreaFeature, type ColorMode, type Filters, type LegendItem,
} from "./policyLogic";
import type { SignReaderJob } from "./types";

function ChipSelect({
  options, value, onChange,
}: { options: string[]; value: string[]; onChange: (v: string[]) => void }) {
  if (options.length === 0) return <div className="muted">No options</div>;
  return (
    <div className="chip-select">
      {options.map((o) => {
        const on = value.includes(o);
        return (
          <button
            key={o}
            type="button"
            className={`chip-btn ${on ? "on" : ""}`}
            aria-pressed={on}
            onClick={() => onChange(on ? value.filter((v) => v !== o) : [...value, o])}
          >
            {o}
          </button>
        );
      })}
    </div>
  );
}

function extractPolygons(json: unknown): AreaFeature[] {
  const out: AreaFeature[] = [];
  const visit = (n: any) => {
    if (!n || typeof n !== "object") return;
    if (n.type === "FeatureCollection") n.features?.forEach(visit);
    else if (n.type === "GeometryCollection") n.geometries?.forEach((g: any) => visit({ type: "Feature", properties: {}, geometry: g }));
    else if (n.type === "Feature") {
      if (n.geometry?.type === "Polygon" || n.geometry?.type === "MultiPolygon") out.push(n as AreaFeature);
      else if (n.geometry?.type === "GeometryCollection") n.geometry.geometries?.forEach((g: any) => visit({ type: "Feature", properties: {}, geometry: g }));
    } else if (n.type === "Polygon" || n.type === "MultiPolygon") {
      out.push({ type: "Feature", properties: {}, geometry: n });
    }
  };
  visit(json);
  return out;
}

export interface SidebarProps {
  schema: string;
  loading: boolean;
  error: string | null;
  counts: { shown: number; total: number };
  basemap: BasemapId;
  onBasemap: (b: BasemapId) => void;
  showZones: boolean;
  onShowZones: (v: boolean) => void;
  colorMode: ColorMode;
  onColorMode: (m: ColorMode) => void;
  legend: LegendItem[];
  filters: Filters;
  onFilters: (f: Filters) => void;
  activities: string[];
  userClasses: string[];
  area: { label: string; features: AreaFeature[] } | null;
  onArea: (a: { label: string; features: AreaFeature[] } | null) => void;
  drawing: boolean;
  drawCount: number;
  onStartDraw: () => void;
  onFinishDraw: () => void;
  onUndoDraw: () => void;
  onCancelDraw: () => void;
  onReset: () => void;
  filtersOn: boolean;
  // assets
  showAssets: boolean;
  onShowAssets: (v: boolean) => void;
  assetKinds: AssetKind[];
  onAssetKinds: (k: AssetKind[]) => void;
  hideUninterpreted: boolean;
  onHideUninterpreted: (v: boolean) => void;
  jobs: SignReaderJob[];
  jobId: string;
  onJobId: (id: string) => void;
  assetStatus: string;
  onSearchZone: (id: string) => void;
  dataInfo: { source: "cache" | "database"; savedAt: number } | null;
  refreshing: boolean;
  onRefresh: () => void;
  searchMessage: string | null;
}

export default function Sidebar(p: SidebarProps) {
  const fileRef = useRef<HTMLInputElement>(null);
  const [areaError, setAreaError] = useState<string | null>(null);
  const [searchText, setSearchText] = useState("");
  const f = p.filters;
  const set = (patch: Partial<Filters>) => p.onFilters({ ...f, ...patch });

  const onFile = async (file: File | undefined) => {
    if (!file) return;
    try {
      const feats = extractPolygons(JSON.parse(await file.text()));
      if (feats.length === 0) throw new Error("No Polygon or MultiPolygon features found.");
      setAreaError(null);
      p.onArea({ label: file.name, features: feats });
    } catch (e) {
      setAreaError(e instanceof Error ? e.message : "Could not read GeoJSON.");
    } finally {
      if (fileRef.current) fileRef.current.value = "";
    }
  };

  return (
    <aside className="sidebar">
      <header className="brand">
        <h1>Curb Explorer</h1>
        <div className="muted">{p.schema ? `schema ${p.schema}` : ""}</div>
      </header>

      {p.error && <div className="notice warn">{p.error}</div>}

      <section>
        <h2>Basemap</h2>
        <div className="segmented" role="group" aria-label="Basemap">
          {BASEMAP_OPTIONS.map((b) => (
            <button key={b.id} className={p.basemap === b.id ? "on" : ""} onClick={() => p.onBasemap(b.id)}>
              {b.label}
            </button>
          ))}
        </div>
      </section>

      <section>
        <h2>Find zone</h2>
        <form
          className="search"
          onSubmit={(e) => { e.preventDefault(); p.onSearchZone(searchText); }}
        >
          <input
            type="search"
            placeholder="Zone ID"
            aria-label="Zone ID"
            value={searchText}
            onChange={(e) => setSearchText(e.target.value)}
          />
          <button className="btn primary" type="submit" disabled={!searchText.trim()}>Search</button>
        </form>
        {p.searchMessage && <div className="notice warn">{p.searchMessage}</div>}
      </section>

      <section>
        <h2>Curb zones</h2>
        <label className="check">
          <input type="checkbox" checked={p.showZones} onChange={(e) => p.onShowZones(e.target.checked)} />
          Show zones
        </label>
        <div className="muted">
          {p.loading ? "Loading…" : `${p.counts.shown.toLocaleString()} of ${p.counts.total.toLocaleString()} zones shown`}
        </div>
        {p.dataInfo && (
          <div className="data-status">
            <span className="muted">
              {p.dataInfo.source === "cache" ? "Cached" : "From database"} ·{" "}
              {new Date(p.dataInfo.savedAt).toLocaleString([], { dateStyle: "medium", timeStyle: "short" })}
            </span>
            <button
              className="btn"
              onClick={p.onRefresh}
              disabled={p.refreshing}
              title="Re-read zones and policies from the database"
            >
              {p.refreshing ? "Refreshing…" : "Refresh"}
            </button>
          </div>
        )}
        <label className="field">
          <span>Color by</span>
          <select value={p.colorMode} onChange={(e) => p.onColorMode(e.target.value as ColorMode)}>
            {COLOR_MODES.map((m) => <option key={m.id} value={m.id}>{m.label}</option>)}
          </select>
        </label>
        <ul className="legend">
          {p.legend.map((l) => (
            <li key={l.label}><span className="swatch" style={{ background: rgbaCss(l.color) }} />{l.label}</li>
          ))}
        </ul>
      </section>

      <section>
        <div className="section-head">
          <h2>Filters</h2>
          <button className="link" onClick={p.onReset} disabled={!p.filtersOn}>Reset</button>
        </div>

        <div className="field">
          <span>Activity</span>
          <ChipSelect options={p.activities} value={f.activities} onChange={(v) => set({ activities: v })} />
        </div>
        <div className="field">
          <span>User class</span>
          <ChipSelect options={p.userClasses} value={f.userClasses} onChange={(v) => set({ userClasses: v })} />
        </div>

        <div className="row">
          <label className="field">
            <span>Day</span>
            <select value={f.day} onChange={(e) => set({ day: e.target.value })}>
              <option value="">Any</option>
              {DAYS.map((d) => <option key={d} value={d}>{d.toUpperCase()}</option>)}
            </select>
          </label>
          <label className="field">
            <span>Time</span>
            <input type="time" value={f.time} onChange={(e) => set({ time: e.target.value })} />
          </label>
        </div>

        <div className="row">
          <label className="field">
            <span>Max stay</span>
            <select
              value={f.maxStay ?? ""}
              onChange={(e) => set({ maxStay: e.target.value === "" ? null : Number(e.target.value) })}
            >
              <option value="">Any</option>
              <option value="15">≤ 15 min</option>
              <option value="30">≤ 30 min</option>
              <option value="60">≤ 1 hr</option>
              <option value="120">≤ 2 hr</option>
            </select>
          </label>
          <label className="field">
            <span>Payment</span>
            <select value={f.paid} onChange={(e) => set({ paid: e.target.value as Filters["paid"] })}>
              <option value="any">Any</option>
              <option value="paid">Paid</option>
              <option value="free">No rate</option>
            </select>
          </label>
        </div>

        <label className="field">
          <span>Policies</span>
          <select value={f.presence} onChange={(e) => set({ presence: e.target.value as Filters["presence"] })}>
            <option value="any">Any</option>
            <option value="none">Zones without a policy</option>
            <option value="some">Zones with a policy</option>
          </select>
        </label>

        <div className="field">
          <span>Location</span>
          {p.drawing ? (
            <div className="draw-bar">
              <span className="muted">Click the map to add vertices ({p.drawCount})</span>
              <div className="btn-row">
                <button className="btn primary" onClick={p.onFinishDraw} disabled={p.drawCount < 3}>Finish</button>
                <button className="btn" onClick={p.onUndoDraw} disabled={p.drawCount === 0}>Undo</button>
                <button className="btn" onClick={p.onCancelDraw}>Cancel</button>
              </div>
            </div>
          ) : (
            <div className="btn-row">
              <button className="btn" onClick={p.onStartDraw}>Draw area</button>
              <button className="btn" onClick={() => fileRef.current?.click()}>Upload GeoJSON</button>
              <input
                ref={fileRef}
                type="file"
                accept=".geojson,.json,application/geo+json,application/json"
                hidden
                onChange={(e) => onFile(e.target.files?.[0])}
              />
            </div>
          )}
          {areaError && <div className="notice warn">{areaError}</div>}
          {p.area && (
            <div className="area-tag">
              <span>{p.area.label} ({p.area.features.length})</span>
              <button className="link" onClick={() => p.onArea(null)}>Clear</button>
            </div>
          )}
        </div>
      </section>

      <section>
        <h2>Assets</h2>
        <label className="check">
          <input type="checkbox" checked={p.showAssets} onChange={(e) => p.onShowAssets(e.target.checked)} />
          Show collected assets
        </label>
        {p.showAssets && (
          <>
            <div className="chip-select">
              {ASSET_KINDS.map((k) => {
                const on = p.assetKinds.includes(k.id);
                return (
                  <button
                    key={k.id}
                    className={`chip-btn ${on ? "on" : ""}`}
                    aria-pressed={on}
                    onClick={() => p.onAssetKinds(on ? p.assetKinds.filter((x) => x !== k.id) : [...p.assetKinds, k.id])}
                  >
                    <span className="swatch" style={{ background: rgbaCss(k.color) }} />{k.label}
                  </button>
                );
              })}
            </div>
            <label className="check">
              <input
                type="checkbox"
                checked={p.hideUninterpreted}
                onChange={(e) => p.onHideUninterpreted(e.target.checked)}
              />
              Hide signs without an interpreted policy
            </label>
            <label className="field">
              <span>Sign-reader job</span>
              <select value={p.jobId} onChange={(e) => p.onJobId(e.target.value)}>
                <option value="">Default (latest per sign)</option>
                {p.jobs.map((j) => (
                  <option key={j.job_id} value={j.job_id}>
                    {j.job_name} · {j.job_timestamp.slice(0, 10)}
                  </option>
                ))}
              </select>
            </label>
            <div className="muted">{p.assetStatus}</div>
          </>
        )}
      </section>
    </aside>
  );
}
