# Boston citywide refresh

The refresh builds a review dataset from Cartegraph and Survey123. The load
creates `boston_processing_<run_id>` and `boston_review_cds_<run_id>` in a single
transaction. Production routing and `public_cds` stay unchanged.

## Configure a run

From the repository root, run `uv sync --locked`. Copy
[`configs/boston/refresh.yaml`](../configs/boston/refresh.yaml) to an ignored
location and use the same copy for every stage.

```powershell
New-Item -ItemType Directory -Force -Path output | Out-Null
$config = "output/boston_refresh.yaml"
if (-not (Test-Path -LiteralPath $config)) {
    Copy-Item -LiteralPath configs/boston/refresh.yaml -Destination $config
}
```

1. Set a unique `run_id` and a fresh `run_directory` under `output/`. Choose a
   local drive or a `gs://` prefix for `photo_archive`, or leave it empty to
   store originals in the run directory. Reads verify the SHA-256 of each photo.
2. Use the normal database tunnel and credentials to run
   `uv run --no-sync scripts/boston_refresh.py audit --config $config`. Select
   the blockface, hydrant, bus stop and parking meter jobs in
   `support_audit.json` and enter their IDs under `support`. The supporting
   snapshot records the selected jobs, counts and hashes in `support/manifest.json`.
3. Set `model_budget_usd` to the approved limit for this run. The template
   supplies no spending limit or job IDs. Keep credentials in the environment.
4. Keep `quality_gate_required` enabled. The quality check needs a passing
   `update_validation.json` in the run directory that matches the current code.
   Obtain this record from the validation process before loading. The CLI checks
   the record and stops if it is missing or stale.

## Sources and evidence

The default Cartegraph input is the weekly CKAN export from
`open_prod.cartegraph_signs_join_attachments_ckan`. Capture checks freshness
and verifies that the publication stayed stable during download. The upstream
feed excludes linked attachments. Missing sign codes do not disqualify records.
Unsupported files remain in the archive with explicit exceptions.

The Boston boundary includes points on its edge. Survey123 capture checks counts
and edit metadata for the parent and repeat layers. It retains surveyed curb cuts
even when no sign photos are attached.

Both screening and reading use `gemini-3.8-flash`, LOW reasoning and HIGH image
resolution. Screening accepts partial and uncertain signs. Only clear absence or
irrelevance is screened out. Meter-zone plaques remain ancillary evidence.

The detailed reader records every sign face, image region, literal text, connected
supplemental plaques, individual fields and unknowns. A visible type with unreadable
hours is retained. Missing information never becomes an all-day rule. Absence is
usable only when the entire relevant face and plaques are visible.

Multiple photos can contribute complementary fields for the same source sign.
Multi-face poles and cross-source matches require documented identities in
`sign_matches.json`, keyed by `observation_id:image_sha256:face_label`, with
`physical_sign_id` and a nonempty `reason`. Proximity alone never merges evidence.
Different-pole or uncertain-location faces remain review evidence.

Readable fields outrank missing fields. Credible contradictory values remain
unresolved. For overlapping executable policies, reliability and completeness
resolve supported conflicts only within the overlapping schedule. The audit records
conflicts of equal credibility and the workflow omits them for the disputed time. Compatible policies
survive. Hydrant, bus-stop and meter policies remain protected. Unsupported
selector/calendar conflicts are retained in the audit and omitted conservatively.
Priorities are not changed to implement source precedence.

`known`, `partial`, `unresolved` and `unknown` coverage are stored separately from
the public CDS response shape. Unknown coverage is not permission to park.

Surveyed cuts are independent non-sign features. The run manifest records that
widths are in feet and coordinates mark each midpoint. Cuts snap at most 30 feet
to original blockfaces in EPSG:2249. Half-widths are measured along each blockface and clipped
at its ends. Ambiguous and unsnapped cuts become exceptions. The overlay follows
tiny-segment handling, retains short spans and overlapping feature associations,
and applies all-time no parking at priority 3 without removing stronger policies.
The review API tables retain each cut boundary as a distinct interval.

## Execution and status

After setting the job IDs and budget, run or resume the workflow. The `all`
command includes model calls, archive writes, and the isolated database load.

```powershell
uv run --no-sync scripts/boston_refresh.py all --config $config
uv run --no-sync scripts/boston_refresh.py status --config $config
```

The workflow lock prevents two full runners. Do not launch an individual capture
or reading stage concurrently with a full run. Checkpoints survive interruption.
Rerunning `all` verifies completed stages and resumes remaining work. A failed
source or operational model request stops subsequent stages. Invalid detailed
model responses after retries become explicit reading exceptions.
The run does not load an incomplete operational reading pass.

Individual stages are `audit`, `support`, `survey`, `cartegraph`, `recover-images`,
`evaluate`, `read`, `prepare`, `review`, `check-quality`, `check-database`, and `load`.
`read --limit N` is a technical check and cannot mark the citywide reading complete.
`load --dry-run` exercises the prepared load and rolls back. `check-database`
validates the live CDS contract, copied supporting inputs and representative
serialization inside a rolled-back transaction.

`model_budget.sqlite` reserves funds before each uncached request, accounts for
retries and thinking tokens, and retains reservations for unknown charges. The
ledger starts with a $2 allowance for compatibility checks. The configured rates
require verification after 2026. Reaching the limit stops new requests and
preserves progress. Storage charges are separate.

## Review artifacts and validation

`prepared/` contains source observations, field-level evidence, candidates, cut
and snapping audits, final geometry, interval policy decisions, and configuration
and input hashes. See `review/` for the following files.

- `sign_review.xlsx` with sign candidates, policy conflicts, source exceptions,
  coordinates, photo references, Street View links and editable decision/notes.
- Matching CSV exports and `coverage.geojson` with review status and cut membership.
- A manifest tying the review package to the exact prepared artifact.

Workbook decisions remain in the review files. They do not modify the database. Preserve reviewed exports before starting a revised
run, and document any sign-identity matches explicitly.
Excel cells exceeding its text limit point to the full value in the matching CSV.

Geometry checks account for every eligible pinned blockface, record inherited
minimum-length exclusions and asset-free isolated fragments removed by the existing
tiny-segment rule, require coverage inside Boston, and detect unexplained
gaps or overlapping intervals. Database loading checks the previously inspected
CDS contract fingerprint and compares all policy tables and zone geometry against
the artifact before commit. Processing and CDS schemas commit together.

Run the offline citywide regressions with
`uv run --no-sync pytest tests/boston_refresh tests/curb_cuts tests/policy_composition -q`.
The separate `evaluate` stage calls the model and scores screening, activity,
hours and arrows against the labeled photos in `tests/sign_reader/test_data/`.
These scores describe the sample only. Verify HTTP and frontend behavior separately.

## Recovery

`recover-images` creates primary-frame JPEGs for decodable MPO originals in a
separate `image_recovery/` supplement. Frozen source attachments remain untouched.
Each derivative records the original hash, archive generation, primary-frame
selection, encoder settings and its own hash. Non-image documents and unsupported
formats remain explicit exclusions. These extra images join the existing reading
pass without invalidating completed image checkpoints.

The reader checkpoints images and saves validation errors under
`model_diagnostics/`. The quality check reconciles selected images, recomputes
candidate conversion and checks omission reasons. The load verifies that the code,
validation record and prepared artifacts match the resulting `quality_gate.json`
before opening a database connection.

To stop after in-flight model requests finish and preserve their results, run:

```powershell
uv run --no-sync scripts/boston_refresh.py stop --config $config
```

Watch status until the workflow reports `needs_resume`, then resume with `all`.
The full runner clears the stop request only after obtaining its exclusive lock.

An interrupted capture or reading pass resumes from immutable checkpoints and the
budget ledger. Do not delete the ledger or edit frozen source files. Changed source
data or interpretation contracts require a new run directory and new schema names.

Local preparation exposes its current step in `preparation_progress.json` and the
`status` command. It builds the Boston boundary buffer once and projects coverage
geometries together. The spatial tolerances and gap/overlap gates are unchanged.
`preparation_checkpoint/` seals the composed candidate before those gates run. A
failed gate records all missing/unexpected blockface IDs or geometry discrepancies
in the progress file. A restart can recheck this candidate without rerunning the
segmenter, policy propagation or photo reading. Source/configuration or producing
code changes invalidate the checkpoint. Validation-only changes permit rechecking.
Only a passing candidate becomes `prepared/` and can proceed through review and
the quality gate to the isolated database schemas.

A failed database transaction leaves neither new schema behind. A successful load
has a `load_report.json` tied to the prepared manifest. The workflow refuses to
overwrite an existing schema. If a review result needs correction, preserve the existing
schema and evidence, then start a new run with a different ID.
