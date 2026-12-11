import { useEffect, useMemo, useState } from "react";
import bbox from "@turf/bbox";
import { loadSnapshot, saveSnapshot } from "./cache";
import { fetchAssets, fetchConfig, fetchJobs, fetchPolicies, fetchZones } from "./api";
import { ASSET_KINDS, assetKinds, assetTooltip, withoutUninterpretedSigns, type AssetKind } from "./assetLogic";
import { buildBasemapStyles, type BasemapId } from "./basemaps";
import Supercluster from "supercluster";
import MapView, { type ClusterItem, type HoverState, type Viewport } from "./MapView";
import { AssetPanel, ZonePanel } from "./Panels";
import Sidebar from "./Sidebar";
import {
  EMPTY_FILTERS, allActivities, allUserClasses, buildColorizer, buildZoneInfos, filtersActive,
  policyText, zoneMatches, zonesInArea,
  type AreaFeature, type ColorMode, type Filters,
} from "./policyLogic";
import type { AssetCollection, AssetFeature, AssetProps, SignReaderJob, ZoneCollection } from "./types";
import type { Policy } from "./types";

const ASSET_MIN_ZOOM = 13;

export default function App() {
  const [zoneData, setZoneData] = useState<ZoneCollection | null>(null);
  const [policies, setPolicies] = useState<Record<string, Policy>>({});
  const [loadError, setLoadError] = useState<string | null>(null);
  const [schema, setSchema] = useState("");
  const [mapboxToken, setMapboxToken] = useState<string | null>(null);
  const basemapStyles = useMemo(() => buildBasemapStyles(mapboxToken), [mapboxToken]);

  const [basemap, setBasemap] = useState<BasemapId>("light");
  const [showZones, setShowZones] = useState(true);
  const [colorMode, setColorMode] = useState<ColorMode>("activity");
  const [filters, setFilters] = useState<Filters>(EMPTY_FILTERS);
  const [area, setArea] = useState<{ label: string; features: AreaFeature[] } | null>(null);
  const [drawing, setDrawing] = useState(false);
  const [drawPoints, setDrawPoints] = useState<[number, number][]>([]);

  const [selectedZoneId, setSelectedZoneId] = useState<string | null>(null);
  const [selectedAsset, setSelectedAsset] = useState<AssetProps | null>(null);
  const [focusTo, setFocusTo] = useState<{ bbox: [number, number, number, number]; nonce: number } | null>(null);
  const [searchMessage, setSearchMessage] = useState<string | null>(null);
  const [hover, setHover] = useState<HoverState | null>(null);

  const [showAssets, setShowAssets] = useState(false);
  const [kinds, setKinds] = useState<AssetKind[]>(ASSET_KINDS.map((k) => k.id));
  const [hideUninterpreted, setHideUninterpreted] = useState(true);
  const [jobs, setJobs] = useState<SignReaderJob[]>([]);
  const [jobId, setJobId] = useState("");
  const [assetData, setAssetData] = useState<AssetCollection | null>(null);
  const [assetError, setAssetError] = useState<string | null>(null);
  const [assetLoading, setAssetLoading] = useState(false);
  const [viewport, setViewport] = useState<Viewport | null>(null);

  /* ----- initial load: browser cache first, database only on refresh ----- */
  const [dataInfo, setDataInfo] = useState<{ source: "cache" | "database"; savedAt: number } | null>(null);
  const [refreshing, setRefreshing] = useState(false);

  const loadFromServer = async (refresh: boolean, schemaName: string) => {
    const [z, p] = await Promise.all([fetchZones(refresh), fetchPolicies(refresh)]);
    const savedAt = Date.now();
    setZoneData(z);
    setPolicies(p);
    setDataInfo({ source: "database", savedAt });
    setLoadError(null);
    void saveSnapshot({ zones: z, policies: p, schema: schemaName, savedAt });
  };

  const refreshData = () => {
    setRefreshing(true);
    loadFromServer(true, schema)
      .catch((e) => setLoadError(`Could not refresh zones: ${e.message}`))
      .finally(() => setRefreshing(false));
  };

  useEffect(() => {
    let cancelled = false;
    (async () => {
      const [cfg, snap] = await Promise.all([
        fetchConfig().catch(() => null),
        loadSnapshot(),
      ]);
      if (cancelled) return;
      const schemaName = cfg?.api_db_schema ?? "";
      setSchema(schemaName);
      setMapboxToken(cfg?.mapbox_token ?? null);
      // Use the cache unless the app now points at a different schema
      if (snap && (!cfg || snap.schema === schemaName)) {
        setZoneData(snap.zones);
        setPolicies(snap.policies);
        setDataInfo({ source: "cache", savedAt: snap.savedAt });
        return;
      }
      try {
        await loadFromServer(false, schemaName);
      } catch (e) {
        if (!cancelled) setLoadError(`Could not load zones: ${(e as Error).message}`);
      }
    })();
    fetchJobs().then(setJobs).catch(() => {});
    return () => { cancelled = true; };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const infos = useMemo(
    () => (zoneData ? buildZoneInfos(zoneData.features, policies) : []),
    [zoneData, policies],
  );
  const infoById = useMemo(() => new Map(infos.map((z) => [z.id, z])), [infos]);
  const activities = useMemo(() => allActivities(infos), [infos]);
  const userClasses = useMemo(() => allUserClasses(infos), [infos]);
  const fitTo = useMemo(
    () => (zoneData && zoneData.features.length ? (bbox(zoneData) as [number, number, number, number]) : null),
    [zoneData],
  );

  /* ----- filtering and coloring ----- */
  const areaIds = useMemo(() => (area ? zonesInArea(infos, area.features) : null), [infos, area]);
  const visible = useMemo(
    () => infos.filter((z) => (!areaIds || areaIds.has(z.id)) && zoneMatches(z, filters)),
    [infos, areaIds, filters],
  );
  const colorizer = useMemo(() => buildColorizer(colorMode, infos), [colorMode, infos]);
  const colorById = useMemo(
    () => new Map(visible.map((z) => [z.id, colorizer.colorOf(z)])),
    [visible, colorizer],
  );

  /* ----- assets, loaded for the current viewport ----- */
  useEffect(() => {
    if (!showAssets || !viewport || viewport.zoom < ASSET_MIN_ZOOM) return;
    const ctrl = new AbortController();
    const [w, s, e, n] = viewport.bbox;
    const padX = (e - w) * 0.25, padY = (n - s) * 0.25;
    setAssetLoading(true);
    const t = setTimeout(() => {
      fetchAssets([w - padX, s - padY, e + padX, n + padY], jobId, ctrl.signal)
        .then((d) => { setAssetData(d); setAssetError(null); })
        .catch((err) => { if (err.name !== "AbortError") setAssetError(`Could not load assets: ${err.message}`); })
        .finally(() => { if (!ctrl.signal.aborted) setAssetLoading(false); });
    }, 300);
    return () => { clearTimeout(t); ctrl.abort(); };
  }, [showAssets, viewport, jobId]);

  const assets = useMemo(
    () => (assetData?.features ?? [])
      .map((f) => (hideUninterpreted ? { ...f, properties: withoutUninterpretedSigns(f.properties) } : f))
      .filter((f) => assetKinds(f.properties).some((k) => kinds.includes(k))),
    [assetData, kinds, hideUninterpreted],
  );
  // Group nearby locations into bubbles; coincident points stay grouped at any zoom.
  const clusterIndex = useMemo(() => {
    const idx = new Supercluster<AssetProps>({ radius: 28, maxZoom: 22, minPoints: 2 });
    idx.load(assets as unknown as Parameters<typeof idx.load>[0]);
    return idx;
  }, [assets]);
  const zoomLevel = viewport ? Math.min(22, Math.floor(viewport.zoom)) : 0;
  const { points: assetPoints, clusters: assetClusters } = useMemo(() => {
    const points: AssetFeature[] = [];
    const clusters: ClusterItem[] = [];
    for (const f of clusterIndex.getClusters([-180, -85, 180, 85], zoomLevel)) {
      const props = f.properties as { cluster?: boolean; cluster_id?: number; point_count?: number };
      if (props.cluster && props.cluster_id != null) {
        const id = props.cluster_id;
        clusters.push({
          id,
          count: props.point_count ?? 0,
          position: f.geometry.coordinates as [number, number],
          leaves: () => clusterIndex.getLeaves(id, Infinity) as unknown as AssetFeature[],
          expansionZoom: () => clusterIndex.getClusterExpansionZoom(id),
        });
      } else {
        points.push(f as unknown as AssetFeature);
      }
    }
    return { points, clusters };
  }, [clusterIndex, zoomLevel]);

  const assetStatus = assetError
    ?? (!viewport || viewport.zoom < ASSET_MIN_ZOOM
      ? `Zoom in to level ${ASSET_MIN_ZOOM}+ to load assets.`
      : assetLoading
        ? "Loading assets…"
        : `${assets.length.toLocaleString()} asset locations in view${assetData?.truncated ? " (truncated – zoom in)" : ""}.`);

  /* ----- zone search ----- */
  const searchZone = (raw: string) => {
    const q = raw.trim().toLowerCase();
    const exact = infoById.get(q) ?? infos.find((z) => z.id.toLowerCase() === q);
    const partial = exact ? [exact] : infos.filter((z) => z.id.toLowerCase().includes(q));
    if (partial.length !== 1) {
      setSearchMessage(partial.length === 0 ? "No zone with that ID." : `${partial.length} zones match; enter more of the ID.`);
      return;
    }
    const z = partial[0];
    const hidden = !visible.some((v) => v.id === z.id);
    setSearchMessage(hidden ? "Zone found, but it is hidden by the current filters or hidden zones layer." : null);
    setSelectedZoneId(z.id);
    setSelectedAsset(null);
    const [w, s, e, n] = bbox(z.feature) as [number, number, number, number];
    // Pad degenerate (very short) zones so the map does not zoom past the basemap
    const pad = 0.0001;
    setFocusTo({ bbox: [w - pad, s - pad, e + pad, n + pad], nonce: Date.now() });
  };

  /* ----- drawing ----- */
  const finishDraw = () => {
    if (drawPoints.length < 3) return;
    const ring = [...drawPoints, drawPoints[0]];
    setArea({
      label: "Drawn area",
      features: [{ type: "Feature", properties: {}, geometry: { type: "Polygon", coordinates: [ring] } }],
    });
    setDrawing(false);
    setDrawPoints([]);
  };

  /* ----- selection / hover ----- */
  const selectedZone = selectedZoneId ? infoById.get(selectedZoneId) ?? null : null;
  const hoveredZone = hover?.kind === "zone" ? infoById.get(hover.id) : null;
  const hoveredAsset = hover?.kind === "asset"
    ? assetData?.features.find((f) => f.properties.asset_location_id === hover.id)?.properties
    : null;

  return (
    <div className="app">
      <Sidebar
        schema={schema}
        loading={!zoneData && !loadError}
        error={loadError}
        counts={{ shown: visible.length, total: infos.length }}
        basemap={basemap}
        onBasemap={setBasemap}
        showZones={showZones}
        onShowZones={setShowZones}
        colorMode={colorMode}
        onColorMode={setColorMode}
        legend={colorizer.legend}
        filters={filters}
        onFilters={setFilters}
        activities={activities}
        userClasses={userClasses}
        area={area}
        onArea={setArea}
        drawing={drawing}
        drawCount={drawPoints.length}
        onStartDraw={() => { setDrawing(true); setDrawPoints([]); setHover(null); }}
        onFinishDraw={finishDraw}
        onUndoDraw={() => setDrawPoints((p) => p.slice(0, -1))}
        onCancelDraw={() => { setDrawing(false); setDrawPoints([]); }}
        onReset={() => { setFilters(EMPTY_FILTERS); setArea(null); }}
        filtersOn={filtersActive(filters, !!area)}
        showAssets={showAssets}
        onShowAssets={setShowAssets}
        assetKinds={kinds}
        onAssetKinds={setKinds}
        hideUninterpreted={hideUninterpreted}
        onHideUninterpreted={setHideUninterpreted}
        jobs={jobs}
        jobId={jobId}
        onJobId={setJobId}
        assetStatus={assetStatus}
        onSearchZone={searchZone}
        dataInfo={dataInfo}
        refreshing={refreshing}
        onRefresh={refreshData}
        searchMessage={searchMessage}
      />

      <main className="map-area">
        <MapView
          basemap={basemap}
          styles={basemapStyles}
          zones={visible}
          colorById={colorById}
          showZones={showZones}
          selectedZone={selectedZone?.feature ?? null}
          assets={assetPoints}
          clusters={assetClusters}
          showAssets={showAssets}
          selectedAssetId={selectedAsset?.asset_location_id ?? null}
          areas={area?.features ?? []}
          drawing={drawing}
          drawPoints={drawPoints}
          fitTo={fitTo}
          focusTo={focusTo}
          onHover={setHover}
          onZoneClick={(id) => { setSelectedZoneId(id); if (id) setSelectedAsset(null); }}
          onAssetClick={(id) => {
            const a = id ? assetData?.features.find((f) => f.properties.asset_location_id === id) : null;
            if (a) { setSelectedAsset(a.properties); setSelectedZoneId(null); }
            else if (!id && !selectedZoneId) setSelectedAsset(null);
          }}
          onDrawPoint={(pt) => setDrawPoints((p) => [...p, pt])}
          onViewport={setViewport}
        />

        {hover && (hoveredZone || hoveredAsset || hover.kind === "cluster") && (
          <div className="tooltip" style={{ left: hover.x + 14, top: hover.y + 14 }}>
            {hoveredZone && (
              <>
                <strong>
                  {[hoveredZone.feature.properties.address_number, hoveredZone.feature.properties.street_name]
                    .filter(Boolean).join(" ") || "Curb zone"}
                  {hoveredZone.feature.properties.street_side ? ` · ${hoveredZone.feature.properties.street_side}` : ""}
                </strong>
                {hoveredZone.policies.length === 0 && <p className="muted">No policies</p>}
                {hoveredZone.policies.slice(0, 4).map((p) => <p key={p.curb_policy_id}>{policyText(p)}</p>)}
                {hoveredZone.policies.length > 4 && <p className="muted">+{hoveredZone.policies.length - 4} more</p>}
              </>
            )}
            {hover.kind === "cluster" && (
              <>
                <strong>{hover.count} asset locations</strong>
                <p className="muted">Click to {(hover.count ?? 0) > 25 ? "zoom in" : "fan out"}.</p>
              </>
            )}
            {hoveredAsset && (
              <>
                <strong>Asset</strong>
                {assetTooltip(hoveredAsset).slice(0, 5).map((l, i) => <p key={i}>{l}</p>)}
              </>
            )}
          </div>
        )}

        {drawing && <div className="map-banner">Drawing: click to add vertices, then press Finish in the sidebar.</div>}

        {selectedZone && <ZonePanel zone={selectedZone} onClose={() => setSelectedZoneId(null)} />}
        {selectedAsset && <AssetPanel asset={selectedAsset} onClose={() => setSelectedAsset(null)} />}
      </main>
    </div>
  );
}
