# Boston Survey123 archive

Run from the repository root after installing the workspace dependencies:

```powershell
.\.venv\Scripts\python.exe scripts/archive_survey123.py
```

This captures the entire configured Boston sign-survey FeatureServer into
`output/survey123_archive` and publishes a verified current copy to
`gs://smart-cds-datasources/survey123/`. It does not run sign processing or write
to a database. It retains driveways, records without photos, and orphan repeats.

Authentication uses `BMAPS_USERNAME` and `BMAPS_PASSWORD` from the environment or
the repository `.env`. An optional `ARCGIS_TOKEN` is accepted; named credentials
are needed to renew it. Google Cloud uses Application Default Credentials,
as the existing Boston photo archiver does. No credentials are exported.

## Files

- `metadata/service.json` and `metadata/<layer-id>.json`: complete API metadata.
- `metadata/<layer-id>_attachments.json`: original attachment inventory including
  original filenames and available EXIF metadata.
- `data/<layer-id>_<name>.json` and `.csv`: complete layer/table records.
- `photos/<layer-id>/<object-id>/<attachment-id>.<ext>`: original attachment bytes.
- `attachments.json` and `.csv`: attachment-to-record relationships, GCS paths,
  byte sizes, SHA-256 hashes, and CRC32C checksums.
- `metadata/exceptions.json`: records with missing photos/geometry, duplicate
  GlobalIDs, and orphan relationships. These source records remain in the export.
- `metadata/export_format.json`: field, geometry, CSV, and current-copy semantics.
- `manifest.json`: capture times, counts, exceptions, status, and all current
  file paths, checksums, GCS URIs, and object generations.

JSON preserves nulls and original API types, including date values in epoch
milliseconds. CSV retains raw field names and values, uses UTF-8, and quotes
commas, quotes, and newlines. Both null and empty string appear blank in CSV;
JSON distinguishes them. Additional point columns contain native x/y/z/m and
the spatial reference, not assumed longitude/latitude. Import free text and
identifiers as text when opening these raw CSVs in a spreadsheet application.

## Integrity and recovery

The exporter enumerates object IDs and checks counts, downloads records in
batches, and verifies exact ID parity. Attachment queries use explicit record
IDs and pagination; the service's unrestricted count-only endpoint is not used.
It compares source IDs, attachment metadata, and edit/schema metadata before
and after capture. If the source changes, capture fails before publication.

Photo checkpoints include the source signature, byte count, SHA-256, and CRC32C.
Rerunning the command resumes verified downloads when that source signature
still matches. Corrupt local files are downloaded again. HTTP requests and
image validation have bounded retries. Original JPEG/PNG bytes are validated
without recompression. A local OS lock prevents simultaneous runs in the same
capture directory; do not run independent capture directories against the same
destination concurrently.

Cloud publication first writes an `in_progress` manifest, then uploads or skips
each file based on size and CRC32C. Generation preconditions protect replacement.
A fresh bucket listing verifies every expected object and generation before the
manifest becomes `complete`; the completed manifest is read back and compared.
An interruption leaves the remote manifest `in_progress`, never a successful
partial export. Rerunning updates the same paths. Unrelated and obsolete objects
are retained; only the completed manifest defines the current archive.

Useful options:

```powershell
# Capture locally, without writing to GCS.
.\.venv\Scripts\python.exe scripts/archive_survey123.py --capture-only

# Retry publication of an existing capture after checking the source is unchanged.
.\.venv\Scripts\python.exe scripts/archive_survey123.py --publish-captured
```

`--service-url`, `--destination`, `--local-dir`, and `--workers` are configurable.
Eight workers are used by default. A different destination requires a new capture
so the attachment index and manifest contain the correct paths. No schedule,
bucket permission change, or deletion is performed.

Run offline regression tests with:

```powershell
.\.venv\Scripts\python.exe -m pytest tests/test_survey_archive.py
```
