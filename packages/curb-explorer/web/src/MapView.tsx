import { useEffect, useMemo, useRef, useState } from "react";
import Map, { useControl, type MapRef } from "react-map-gl/maplibre";
import { MapboxOverlay, type MapboxOverlayProps } from "@deck.gl/mapbox";
import { GeoJsonLayer, LineLayer, PathLayer, ScatterplotLayer, TextLayer } from "@deck.gl/layers";
import type { Feature, Polygon } from "geojson";
import "maplibre-gl/dist/maplibre-gl.css";
import type { StyleSpecification } from "maplibre-gl";
import type { BasemapId } from "./basemaps";
import { ASSET_KINDS, primaryKind } from "./assetLogic";
import type { AreaFeature, RGBA, ZoneInfo } from "./policyLogic";
import type { AssetFeature, ZoneFeature } from "./types";

function DeckOverlay(props: MapboxOverlayProps) {
  const overlay = useControl<MapboxOverlay>(() => new MapboxOverlay(props));
  overlay.setProps(props);
  return null;
}

export interface HoverState {
  x: number;
  y: number;
  kind: "zone" | "asset" | "cluster";
  id: string;
  count?: number;
}

/** A group of nearby asset locations drawn as one bubble. */
export interface ClusterItem {
  id: number;
  count: number;
  position: [number, number];
  leaves: () => AssetFeature[];
  expansionZoom: () => number;
}

interface Spider {
  clusterId: number;
  center: [number, number];
  items: { feature: AssetFeature; position: [number, number] }[];
}

const SPIDER_MAX = 25; // larger clusters zoom in instead of fanning out
const MAX_ZOOM = 20;

export interface Viewport {
  bbox: [number, number, number, number];
  zoom: number;
}

interface Props {
  basemap: BasemapId;
  styles: Record<BasemapId, StyleSpecification>;
  zones: ZoneInfo[];
  colorById: Map<string, RGBA>;
  showZones: boolean;
  selectedZone: ZoneFeature | null;
  assets: AssetFeature[]; // un-clustered single locations
  clusters: ClusterItem[];
  showAssets: boolean;
  selectedAssetId: string | null;
  areas: AreaFeature[];
  drawing: boolean;
  drawPoints: [number, number][];
  fitTo: [number, number, number, number] | null;
  focusTo: { bbox: [number, number, number, number]; nonce: number } | null;
  onHover: (h: HoverState | null) => void;
  onZoneClick: (id: string | null) => void;
  onAssetClick: (id: string | null) => void;
  onDrawPoint: (p: [number, number]) => void;
  onViewport: (v: Viewport) => void;
}

const INITIAL = { longitude: -71.0589, latitude: 42.3601, zoom: 12 };

export default function MapView(p: Props) {
  const mapRef = useRef<MapRef>(null);
  const style = p.styles[p.basemap];

  const zoneFeatures = useMemo(() => p.zones.map((z) => z.feature), [p.zones]);

  // Exploded ("spiderfied") cluster. Positions are fixed in lng/lat, so it is
  // dropped when the zoom changes or the cluster set changes.
  const [spider, setSpider] = useState<Spider | null>(null);
  useEffect(() => setSpider(null), [p.clusters, p.showAssets]);

  const openCluster = (c: ClusterItem) => {
    const map = mapRef.current?.getMap();
    if (!map) return;
    const leaves = c.leaves();
    if (leaves.length > SPIDER_MAX && c.expansionZoom() <= MAX_ZOOM) {
      map.easeTo({ center: c.position, zoom: Math.min(c.expansionZoom(), MAX_ZOOM) });
      return;
    }
    const shown = leaves.slice(0, 40);
    const origin = map.project(c.position);
    const radius = Math.max(40, (shown.length * 22) / (2 * Math.PI));
    setSpider({
      clusterId: c.id,
      center: c.position,
      items: shown.map((feature, i) => {
        const a = -Math.PI / 2 + (2 * Math.PI * i) / shown.length;
        const ll = map.unproject([origin.x + radius * Math.cos(a), origin.y + radius * Math.sin(a)]);
        return { feature, position: [ll.lng, ll.lat] as [number, number] };
      }),
    });
  };

  useEffect(() => {
    if (p.fitTo && mapRef.current) {
      mapRef.current.fitBounds(
        [[p.fitTo[0], p.fitTo[1]], [p.fitTo[2], p.fitTo[3]]],
        { padding: 60, duration: 0 },
      );
    }
  }, [p.fitTo]);

  useEffect(() => {
    if (p.focusTo && mapRef.current) {
      const [w, s, e, n] = p.focusTo.bbox;
      mapRef.current.fitBounds([[w, s], [e, n]], { padding: 120, maxZoom: 19, duration: 800 });
    }
  }, [p.focusTo]);

  const emitViewport = () => {
    const m = mapRef.current?.getMap();
    if (!m) return;
    const b = m.getBounds();
    p.onViewport({ bbox: [b.getWest(), b.getSouth(), b.getEast(), b.getNorth()], zoom: m.getZoom() });
  };

  const drawPolygon: Feature<Polygon> | null = useMemo(
    () =>
      p.drawPoints.length >= 3
        ? {
            type: "Feature",
            properties: {},
            geometry: { type: "Polygon", coordinates: [[...p.drawPoints, p.drawPoints[0]]] },
          }
        : null,
    [p.drawPoints],
  );

  const layers = [
    // Uploaded / drawn area
    new GeoJsonLayer({
      id: "area",
      data: p.areas,
      stroked: true,
      filled: true,
      getFillColor: [37, 99, 235, 36],
      getLineColor: [37, 99, 235, 230],
      getLineWidth: 2,
      lineWidthUnits: "pixels",
      pickable: false,
    }),
    // Halo under the selected zone
    new GeoJsonLayer({
      id: "zone-selected",
      data: p.selectedZone && p.showZones ? [p.selectedZone] : [],
      getLineColor: [15, 23, 42, 235],
      getLineWidth: 11,
      lineWidthUnits: "pixels",
      lineCapRounded: true,
      pickable: false,
    }),
    new GeoJsonLayer<ZoneFeature["properties"]>({
      id: "zones",
      data: p.showZones ? (zoneFeatures as never) : [],
      pickable: !p.drawing,
      autoHighlight: true,
      highlightColor: [255, 255, 255, 170],
      getLineColor: (f) => p.colorById.get((f as unknown as ZoneFeature).properties.curb_zone_id) ?? [140, 146, 156, 200],
      getLineWidth: 5,
      lineWidthUnits: "pixels",
      lineWidthMinPixels: 3,
      lineCapRounded: true,
      updateTriggers: { getLineColor: [p.colorById] },
    }),
    new ScatterplotLayer<AssetFeature>({
      id: "assets",
      data: p.showAssets ? p.assets : [],
      pickable: !p.drawing,
      autoHighlight: true,
      highlightColor: [255, 255, 255, 200],
      getPosition: (f) => f.geometry.coordinates as [number, number],
      radiusUnits: "pixels",
      getRadius: (f) => (f.properties.asset_location_id === p.selectedAssetId ? 10 : 6),
      stroked: true,
      lineWidthUnits: "pixels",
      getLineWidth: (f) => (f.properties.asset_location_id === p.selectedAssetId ? 3 : 1.5),
      getLineColor: [255, 255, 255, 255],
      getFillColor: (f) => ASSET_KINDS.find((k) => k.id === primaryKind(f.properties))!.color,
      updateTriggers: { getRadius: [p.selectedAssetId], getLineWidth: [p.selectedAssetId] },
    }),
    // Clusters of nearby asset locations (click to fan out or zoom in)
    new ScatterplotLayer<ClusterItem>({
      id: "clusters",
      data: p.showAssets ? p.clusters.filter((c) => c.id !== spider?.clusterId) : [],
      pickable: !p.drawing,
      autoHighlight: true,
      highlightColor: [255, 255, 255, 120],
      getPosition: (c) => c.position,
      radiusUnits: "pixels",
      getRadius: (c) => (c.count > 99 ? 17 : 14),
      stroked: true,
      lineWidthUnits: "pixels",
      getLineWidth: 2,
      getLineColor: [255, 255, 255, 255],
      getFillColor: [51, 65, 85, 240],
    }),
    new TextLayer<ClusterItem>({
      id: "cluster-counts",
      data: p.showAssets ? p.clusters.filter((c) => c.id !== spider?.clusterId) : [],
      pickable: false,
      getPosition: (c) => c.position,
      getText: (c) => String(c.count),
      getSize: 13,
      getColor: [255, 255, 255, 255],
      getTextAnchor: "middle",
      getAlignmentBaseline: "center",
      fontWeight: 700,
    }),
    // Exploded cluster: legs plus individually clickable locations
    new LineLayer<Spider["items"][number]>({
      id: "spider-legs",
      data: spider && p.showAssets ? spider.items : [],
      getSourcePosition: () => spider!.center,
      getTargetPosition: (d) => d.position,
      getColor: [71, 85, 105, 200],
      getWidth: 1.5,
      widthUnits: "pixels",
      pickable: false,
    }),
    new ScatterplotLayer<Spider["items"][number]>({
      id: "spider-leaves",
      data: spider && p.showAssets ? spider.items : [],
      pickable: !p.drawing,
      autoHighlight: true,
      highlightColor: [255, 255, 255, 200],
      getPosition: (d) => d.position,
      radiusUnits: "pixels",
      getRadius: (d) => (d.feature.properties.asset_location_id === p.selectedAssetId ? 10 : 7),
      stroked: true,
      lineWidthUnits: "pixels",
      getLineWidth: (d) => (d.feature.properties.asset_location_id === p.selectedAssetId ? 3 : 1.5),
      getLineColor: [255, 255, 255, 255],
      getFillColor: (d) => ASSET_KINDS.find((k) => k.id === primaryKind(d.feature.properties))!.color,
      updateTriggers: { getRadius: [p.selectedAssetId], getLineWidth: [p.selectedAssetId] },
    }),
    // Drawing preview
    new GeoJsonLayer({
      id: "draw-polygon",
      data: drawPolygon ? [drawPolygon] : [],
      getFillColor: [37, 99, 235, 40],
      getLineColor: [0, 0, 0, 0],
      pickable: false,
    }),
    new PathLayer<[number, number][]>({
      id: "draw-path",
      data: p.drawPoints.length > 1 ? [p.drawPoints] : [],
      getPath: (d) => d,
      getColor: [37, 99, 235, 255],
      getWidth: 2,
      widthUnits: "pixels",
      pickable: false,
    }),
    new ScatterplotLayer<[number, number]>({
      id: "draw-vertices",
      data: p.drawPoints,
      getPosition: (d) => d,
      getFillColor: [255, 255, 255, 255],
      getLineColor: [37, 99, 235, 255],
      stroked: true,
      getLineWidth: 2,
      lineWidthUnits: "pixels",
      radiusUnits: "pixels",
      getRadius: 5,
      pickable: false,
    }),
  ];

  return (
    <Map
      ref={mapRef}
      initialViewState={INITIAL}
      mapStyle={style}
      doubleClickZoom={!p.drawing}
      onZoomStart={() => setSpider(null)}
      onLoad={emitViewport}
      onMoveEnd={emitViewport}
      style={{ width: "100%", height: "100%" }}
    >
      <DeckOverlay
        layers={layers}
        getCursor={({ isHovering }: { isHovering: boolean }) =>
          p.drawing ? "crosshair" : isHovering ? "pointer" : "grab"
        }
        onHover={(info) => {
          if (!info.object || p.drawing) return p.onHover(null);
          if (info.layer?.id === "zones") {
            p.onHover({ x: info.x, y: info.y, kind: "zone", id: (info.object as ZoneFeature).properties.curb_zone_id });
          } else if (info.layer?.id === "assets") {
            p.onHover({ x: info.x, y: info.y, kind: "asset", id: (info.object as AssetFeature).properties.asset_location_id });
          } else if (info.layer?.id === "spider-leaves") {
            const f = (info.object as Spider["items"][number]).feature;
            p.onHover({ x: info.x, y: info.y, kind: "asset", id: f.properties.asset_location_id });
          } else if (info.layer?.id === "clusters") {
            const c = info.object as ClusterItem;
            p.onHover({ x: info.x, y: info.y, kind: "cluster", id: String(c.id), count: c.count });
          } else p.onHover(null);
        }}
        onClick={(info) => {
          if (p.drawing) {
            if (info.coordinate) p.onDrawPoint([info.coordinate[0], info.coordinate[1]]);
            return;
          }
          if (info.layer?.id === "zones" && info.object) {
            p.onZoneClick((info.object as ZoneFeature).properties.curb_zone_id);
          } else if (info.layer?.id === "assets" && info.object) {
            p.onAssetClick((info.object as AssetFeature).properties.asset_location_id);
          } else if (info.layer?.id === "spider-leaves" && info.object) {
            p.onAssetClick((info.object as Spider["items"][number]).feature.properties.asset_location_id);
          } else if (info.layer?.id === "clusters" && info.object) {
            openCluster(info.object as ClusterItem);
          } else {
            setSpider(null);
            p.onZoneClick(null);
            p.onAssetClick(null);
          }
        }}
      />
    </Map>
  );
}
