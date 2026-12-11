# curb-explorer

Web app for exploring the final CDS curb zones and their policies on a map, and
(optionally) the collected assets (signs and non-sign features) with their
interpreted policies and photos.

- **Backend** (`src/curb_explorer`): read-only FastAPI service over Postgres. It
  reads `vw_curb_zones` / `vw_curb_policies` from the final schema, and assets,
  sign policies and images from the staging schema.
- **Frontend** (`web/`): React + Vite + TypeScript, deck.gl on a MapLibre basemap.

## Features

- All active curb zones, with hover (policy descriptions) and click (structured
  rules, time spans, rates, colors).
- Find a zone by ID (zooms to it and opens its details).
- Color zones by primary activity, policy color, priority, max stay, paid/free,
  number of policies, or street side.
- Filter by activity, user class, day/time, max stay, paid/free, zones with or
  without policies, and location (uploaded GeoJSON polygon or a polygon drawn on
  the map).
- Basemaps: light, streets, satellite.
- Asset layer: sign / non-sign / meter locations with hover + click detail, the
  sign photo (S3/GCS signed URLs) and interpreted policies (`cds_override` shown
  first, then the AI policy, arrow and commentary).

## Configuration

Reads the repo-root `.env` (see `env_template`). Besides `DB_HOST`, `DB_PORT`,
`DB_USER`, `DB_PASSWORD`:

| Variable | Default | Meaning |
| --- | --- | --- |
| `API_DB_NAME` / `API_DB_SCHEMA` | `cds` / `chinatown_cds` | Database + schema with the final views |
| `STAGING_DB_NAME` / `STAGING_DB_SCHEMA` | same as API | Database + schema with assets, signs, images, sign policies |
| `SIGN_READER_JOB_IDS` | all jobs | Comma-separated sign-reader jobs for the asset layer (the UI can also pick one) |
| `AWS_REGION`, AWS credentials | boto3 defaults | Used to presign `s3://` image URIs |
| `DB_SSLMODE` | unset | Passed to Postgres, e.g. `require` |
| `LOCAL_DATA_DIR` | unset | Serve zones/policies from `zones.json` + `policies.json` in this directory (same shapes as `/api/zones` and `/api/policies`) instead of the final views, e.g. to inspect a pipeline run that was not written to the database. Assets still come from the staging schema. |

Connections set `default_transaction_read_only=on`; the app never writes.

Images: `s3://` and `gs://` URIs get short-lived signed URLs (GCS signing uses the
service account in `GCS_TOKEN_PATH`; without a usable key the backend streams the
image itself using application default credentials). `http(s)://` URIs are used
as-is. Local paths cannot be loaded by the browser and are reported as unavailable.
Images are shown only for assets, not for zone policies (the final DB keeps no
lineage back to source signs).

## Running (development)

```sh
# Terminal 1 - API on :8000 (from repo root)
uv run --package curb-explorer python -m curb_explorer

# Terminal 2 - frontend on :5173, proxies /api to :8000
cd packages/curb-explorer/web
npm install
npm run dev
```

## Running (single process)

```sh
cd packages/curb-explorer/web && npm install && npm run build
cd ../../.. && uv run --package curb-explorer python -m curb_explorer
# open http://127.0.0.1:8000
```

## Notes

- Zones and policies are cached in the backend's memory and in the browser
  (IndexedDB), so reloads don't hit the database. The sidebar's Refresh button
  re-reads both from the database. The browser cache is also dropped when
  `API_DB_SCHEMA` changes.
- Zones and policies are loaded once and filtered/colored in the browser, which
  is comfortable for neighborhood-sized datasets (thousands of zones). Citywide
  loads may need server-side filtering.
- "Primary policy" for coloring is the one with the lowest `priority` number
  (null last).
- Basemaps: with `MAPBOX_TOKEN` set (a public `pk.` token), Light / Streets /
  Satellite use Mapbox's `light-v11`, `streets-v12` and `satellite-streets-v12`
  styles as raster tiles. Without it, key-free Esri raster tiles are used. The
  token is sent to the browser, so use a public, URL-restricted token.
