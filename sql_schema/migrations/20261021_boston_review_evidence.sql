-- Run only inside a newly created, isolated Boston processing schema.
-- __SCHEMA__ is replaced by a validated, quoted schema identifier by the runner.
ALTER TABLE __SCHEMA__.nonsign_features ADD COLUMN width_ft double precision;
ALTER TABLE __SCHEMA__.nonsign_features ADD CONSTRAINT positive_cut_width CHECK (
    feature_type <> 'curb_cut' OR
    (width_ft IS NOT NULL AND width_ft > 0 AND width_ft < 'Infinity'::double precision)
);
CREATE TABLE __SCHEMA__.curb_segment_features (
    segment_id uuid NOT NULL REFERENCES __SCHEMA__.curb_segments(segment_id),
    feature_id uuid NOT NULL REFERENCES __SCHEMA__.nonsign_features(feature_id),
    PRIMARY KEY (segment_id, feature_id)
);
CREATE TABLE __SCHEMA__.source_observations (
    observation_id text PRIMARY KEY,
    source text NOT NULL,
    original_point geometry(Point,4326) NOT NULL,
    evidence jsonb NOT NULL
);
CREATE TABLE __SCHEMA__.sign_readings (
    reading_id text PRIMARY KEY,
    observation_id text NOT NULL REFERENCES __SCHEMA__.source_observations(observation_id),
    image_sha256 text NOT NULL,
    result jsonb NOT NULL
);
CREATE TABLE __SCHEMA__.review_exceptions (
    exception_id text PRIMARY KEY,
    category text NOT NULL,
    details jsonb NOT NULL
);
CREATE TABLE __SCHEMA__.review_candidates (
    candidate_id uuid PRIMARY KEY,
    status text NOT NULL CHECK (status IN ('ready','partial')),
    evidence jsonb NOT NULL
);
CREATE TABLE __SCHEMA__.review_coverage (
    segment_id uuid PRIMARY KEY REFERENCES __SCHEMA__.curb_segments(segment_id),
    status text NOT NULL CHECK (status IN ('known','partial','unresolved','unknown')),
    audit jsonb NOT NULL
);
