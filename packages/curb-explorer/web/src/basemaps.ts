import type { StyleSpecification } from "maplibre-gl";

export type BasemapId = "light" | "streets" | "satellite";

export const BASEMAP_OPTIONS: { id: BasemapId; label: string }[] = [
  { id: "light", label: "Light" },
  { id: "streets", label: "Streets" },
  { id: "satellite", label: "Satellite" },
];

/** Raster basemap: one tile source, one layer. */
function rasterStyle(tiles: string[], attribution: string, maxzoom: number): StyleSpecification {
  return {
    version: 8,
    sources: { base: { type: "raster", tiles, tileSize: 256, maxzoom, attribution } },
    layers: [{ id: "base", type: "raster", source: "base" }],
  };
}

const ESRI = "https://server.arcgisonline.com/ArcGIS/rest/services";
const esri = (service: string) => [`${ESRI}/${service}/MapServer/tile/{z}/{y}/{x}`];

const MAPBOX_ATTR = "© Mapbox © OpenStreetMap contributors";
// Same Mapbox styles geotoolkit.app offers, served as raster tiles (@2x = crisp on HiDPI)
const mapbox = (styleId: string, token: string) => [
  `https://api.mapbox.com/styles/v1/mapbox/${styleId}/tiles/256/{z}/{x}/{y}@2x?access_token=${encodeURIComponent(token)}`,
];

/** Mapbox styles when a token is configured, otherwise key-free Esri tiles. */
export function buildBasemapStyles(mapboxToken?: string | null): Record<BasemapId, StyleSpecification> {
  if (mapboxToken) {
    return {
      light: rasterStyle(mapbox("light-v11", mapboxToken), MAPBOX_ATTR, 22),
      streets: rasterStyle(mapbox("streets-v12", mapboxToken), MAPBOX_ATTR, 22),
      satellite: rasterStyle(mapbox("satellite-streets-v12", mapboxToken), MAPBOX_ATTR, 22),
    };
  }
  return {
    light: rasterStyle(esri("Canvas/World_Light_Gray_Base"), "Tiles © Esri — Esri, HERE, Garmin, OpenStreetMap contributors", 16),
    streets: rasterStyle(esri("World_Street_Map"), "Tiles © Esri — Esri, HERE, Garmin, USGS, NGA, OpenStreetMap contributors", 19),
    satellite: rasterStyle(esri("World_Imagery"), "Imagery © Esri, Maxar, Earthstar Geographics", 19),
  };
}
