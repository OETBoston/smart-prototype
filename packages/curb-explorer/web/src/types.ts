import type { Feature, FeatureCollection, LineString, MultiLineString, Point } from "geojson";

export interface Rule {
  rule_id?: string;
  name?: string | null;
  description?: string | null;
  activity?: string | null;
  max_stay?: number | null;
  max_stay_unit?: string | null;
  no_return?: number | null;
  no_return_unit?: string | null;
  user_classes?: string[] | null;
  user_classes_except?: string[] | null;
  purposes?: string[] | null;
}

export interface TimeSpan {
  time_span_id?: string;
  start_date?: string | null;
  end_date?: string | null;
  days_of_week?: string[] | null;
  days_of_month?: number[] | null;
  weeks_of_month?: number[] | null;
  months?: number[] | null;
  time_of_day_start?: string | null;
  time_of_day_end?: string | null;
  designated_period?: string | null;
  designated_period_except?: boolean | null;
}

export interface Rate {
  rate_id?: string;
  rate?: number | null;
  rate_unit?: string | null;
  rate_unit_period?: string | null;
  increment_duration?: number | null;
  increment_amount?: number | null;
  start_duration?: number | null;
  end_duration?: number | null;
  max_fee?: number | null;
}

export interface PolicyColor {
  primary_color?: string | null;
  primary_pattern_type?: string | null;
  primary_border_color?: string | null;
  secondary_color?: string | null;
  secondary_border_color?: string | null;
}

/** A CDS policy body (shared by final policies and sign/meter policies). */
export interface PolicyBody {
  priority?: number | null;
  rules?: Rule[] | null;
  time_spans?: TimeSpan[] | null;
  rates?: Rate[] | null;
}

export interface Policy extends PolicyBody {
  curb_policy_id: string;
  name?: string | null;
  description?: string | null;
  published_date?: string | null;
  policy_color?: PolicyColor | null;
}

export interface ZoneProps {
  curb_zone_id: string;
  curb_policy_ids: string[];
  name?: string | null;
  description?: string | null;
  street_name?: string | null;
  address_number?: string | null;
  cross_street_start_name?: string | null;
  street_side?: string | null;
  length?: number | null;
  width?: number | null;
  num_spaces?: number | null;
  parking_angle?: string | null;
  jurisdiction_type?: string | null;
  owner_name?: string | null;
  user_zone_id?: string | null;
  median?: boolean | null;
  entire_roadway?: boolean | null;
  start_date?: string | null;
  last_updated_date?: string | null;
  published_date?: string | null;
}

export type ZoneFeature = Feature<LineString | MultiLineString, ZoneProps>;
export type ZoneCollection = FeatureCollection<LineString | MultiLineString, ZoneProps>;

export interface ImageRef {
  image_id: string;
  image_date?: string | null;
  uri_scheme?: string | null;
}

export interface SignPolicyRow {
  sign_policy_id: string;
  job_id: string;
  policy: PolicyBody | null;
  arrow?: string | null;
  ai_commentary?: string | null;
  cds_override?: string | null;
  cds_override_commentary?: string | null;
}

export interface SignAsset {
  sign_id: string;
  source_sign_id?: string | null;
  sign_type_code?: string | null;
  sign_notes?: string | null;
  added_date?: string | null;
  sign_removed_date?: string | null;
  images: ImageRef[];
  policies: SignPolicyRow[];
}

export interface NonSignFeature {
  feature_id: string;
  feature_type: string;
  feature_description?: string | null;
}

export interface MeterAsset {
  meter_policy_id: string;
  name: string;
  role: "start" | "end";
  policy: PolicyBody | null;
}

export interface AssetProps {
  asset_location_id: string;
  source_location_id?: string | null;
  signs: SignAsset[];
  features: NonSignFeature[];
  meters: MeterAsset[];
}

export type AssetFeature = Feature<Point, AssetProps>;
export type AssetCollection = FeatureCollection<Point, AssetProps> & { truncated?: boolean };

export interface SignReaderJob {
  job_id: string;
  job_name: string;
  job_description?: string | null;
  job_timestamp: string;
}

export type ImageResult = { url: string } | { unavailable: string };
