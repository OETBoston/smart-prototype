import { useEffect, useState } from "react";
import { fetchImageUrls } from "./api";
import { effectivePolicy, parseOverride } from "./assetLogic";
import {
  cssColor, formatMinutes, formatRate, formatTimeSpan, maxStayMinutes, rgbaCss, policyText,
  type ZoneInfo,
} from "./policyLogic";
import type { AssetProps, ImageResult, Policy, PolicyBody, SignAsset, SignPolicyRow } from "./types";

const fmtDate = (s?: string | null) => (s ? s.slice(0, 10) : "—");

function Chips({ items, tone }: { items?: string[] | null; tone?: "except" }) {
  if (!items?.length) return null;
  return (
    <span className="chips">
      {items.map((i) => (
        <span key={i} className={`chip ${tone ?? ""}`}>{tone === "except" ? `not ${i}` : i}</span>
      ))}
    </span>
  );
}

/** Structured view of any CDS policy body (final policy, sign policy, meter policy). */
export function PolicyBodyView({ policy }: { policy: PolicyBody }) {
  const rules = policy.rules ?? [], spans = policy.time_spans ?? [], rates = policy.rates ?? [];
  return (
    <div className="policy-body">
      {rules.length > 0 && (
        <section>
          <h5>Rules</h5>
          <ul className="rows">
            {rules.map((r, i) => (
              <li key={r.rule_id ?? i}>
                <strong>{r.activity ?? "unspecified"}</strong>
                {r.max_stay != null && <span className="kv">max stay {formatMinutes(maxStayMinutes(r) ?? 0)}</span>}
                {r.no_return != null && <span className="kv">no return {r.no_return} {r.no_return_unit}</span>}
                <Chips items={r.user_classes} />
                <Chips items={r.user_classes_except} tone="except" />
                {r.purposes?.length ? <span className="kv">purposes: {r.purposes.join(", ")}</span> : null}
                {r.description && <div className="muted">{r.description}</div>}
              </li>
            ))}
          </ul>
        </section>
      )}
      <section>
        <h5>When</h5>
        {spans.length ? (
          <ul className="rows">
            {spans.map((t, i) => <li key={t.time_span_id ?? i}>{formatTimeSpan(t)}</li>)}
          </ul>
        ) : <div className="muted">No time restriction (always)</div>}
      </section>
      {rates.length > 0 && (
        <section>
          <h5>Rates</h5>
          <ul className="rows">
            {rates.map((r, i) => (
              <li key={r.rate_id ?? i}>
                <strong>{formatRate(r)}</strong>
                {r.max_fee != null && <span className="kv">max fee {r.max_fee}</span>}
                {r.increment_duration != null && <span className="kv">per {r.increment_duration} min increments</span>}
              </li>
            ))}
          </ul>
        </section>
      )}
    </div>
  );
}

export function PolicyCard({ policy }: { policy: Policy }) {
  const c = policy.policy_color;
  const swatch = cssColor(c?.primary_color);
  return (
    <article className="card">
      <header>
        {swatch && <span className="swatch" style={{ background: rgbaCss(swatch) }} title={c?.primary_color ?? ""} />}
        <h4>{policy.name || "Policy"}</h4>
        {policy.priority != null && <span className="badge">priority {policy.priority}</span>}
      </header>
      <p className="desc">{policyText(policy)}</p>
      <PolicyBodyView policy={policy} />
    </article>
  );
}

function Field({ k, v }: { k: string; v: unknown }) {
  if (v == null || v === "") return null;
  return <><dt>{k}</dt><dd>{String(v)}</dd></>;
}

export function ZonePanel({ zone, onClose }: { zone: ZoneInfo; onClose: () => void }) {
  const p = zone.feature.properties;
  const title = [p.address_number, p.street_name].filter(Boolean).join(" ") || p.name || "Curb zone";
  return (
    <aside className="detail">
      <header className="detail-head">
        <div>
          <h3>{title}</h3>
          <div className="muted">
            {[p.street_side && `${p.street_side} side`, p.cross_street_start_name && `from ${p.cross_street_start_name}`].filter(Boolean).join(" · ")}
          </div>
        </div>
        <button className="icon-btn" onClick={onClose} aria-label="Close">×</button>
      </header>
      <div className="detail-body">
        <dl className="fields">
          <Field k="Zone ID" v={p.curb_zone_id} />
          <Field k="Length" v={p.length != null ? `${p.length} m` : null} />
          <Field k="Width" v={p.width} />
          <Field k="Spaces" v={p.num_spaces} />
          <Field k="Parking angle" v={p.parking_angle} />
          <Field k="Jurisdiction" v={p.jurisdiction_type} />
          <Field k="Owner" v={p.owner_name} />
          <Field k="Median" v={p.median} />
          <Field k="Entire roadway" v={p.entire_roadway} />
          <Field k="Last updated" v={fmtDate(p.last_updated_date)} />
        </dl>
        <h4 className="section">Policies ({zone.policies.length})</h4>
        {zone.policies.length === 0 && <div className="muted">No policies attached.</div>}
        {zone.policies.map((pol) => <PolicyCard key={pol.curb_policy_id} policy={pol} />)}
      </div>
    </aside>
  );
}

/* ---------- assets ---------- */

function useImageUrls(signs: SignAsset[]) {
  const [urls, setUrls] = useState<Record<string, ImageResult>>({});
  const [error, setError] = useState<string | null>(null);
  const key = signs.flatMap((s) => s.images.map((i) => i.image_id)).join(",");
  useEffect(() => {
    let cancelled = false;
    setUrls({}); setError(null);
    if (!key) return;
    fetchImageUrls(key.split(","))
      .then((u) => !cancelled && setUrls(u))
      .catch((e) => !cancelled && setError(String(e.message ?? e)));
    return () => { cancelled = true; };
  }, [key]);
  return { urls, error };
}

function SignImages({ sign, urls, error }: { sign: SignAsset; urls: Record<string, ImageResult>; error: string | null }) {
  if (sign.images.length === 0) return <div className="muted">No image recorded for this sign.</div>;
  if (error) return <div className="notice warn">Could not load images: {error}</div>;
  return (
    <div className="images">
      {sign.images.map((im) => {
        const r = urls[im.image_id];
        if (!r) return <div key={im.image_id} className="img-ph">Loading image…</div>;
        if ("unavailable" in r) return <div key={im.image_id} className="notice">{r.unavailable}</div>;
        return (
          <a key={im.image_id} href={r.url} target="_blank" rel="noreferrer" title={fmtDate(im.image_date)}>
            <img src={r.url} alt={`Sign ${sign.sign_type_code ?? ""}`} loading="lazy" />
          </a>
        );
      })}
    </div>
  );
}

function SignPolicyView({ row }: { row: SignPolicyRow }) {
  const override = parseOverride(row.cds_override);
  const effective = effectivePolicy(row);
  return (
    <article className="card">
      <header>
        <h4>{override ? "Reviewed policy" : "AI-interpreted policy"}</h4>
        {row.arrow && <span className="badge">arrow: {row.arrow}</span>}
      </header>
      {typeof effective === "string" ? <p className="desc">{effective}</p> : effective ? <PolicyBodyView policy={effective} /> : null}
      {row.cds_override_commentary && <p className="muted"><strong>Reviewer:</strong> {row.cds_override_commentary}</p>}
      {override && row.policy && (
        <details>
          <summary>Original AI interpretation</summary>
          <PolicyBodyView policy={row.policy} />
        </details>
      )}
      {row.ai_commentary && (
        <details>
          <summary>AI commentary</summary>
          <p className="muted">{row.ai_commentary}</p>
        </details>
      )}
    </article>
  );
}

export function AssetPanel({ asset, onClose }: { asset: AssetProps; onClose: () => void }) {
  const { urls, error } = useImageUrls(asset.signs);
  return (
    <aside className="detail">
      <header className="detail-head">
        <div>
          <h3>Asset location</h3>
          <div className="muted">
            {[asset.source_location_id && `source ${asset.source_location_id}`,
              `${asset.signs.length} sign${asset.signs.length === 1 ? "" : "s"}`].filter(Boolean).join(" · ")}
          </div>
        </div>
        <button className="icon-btn" onClick={onClose} aria-label="Close">×</button>
      </header>
      <div className="detail-body">
        {asset.signs.map((s) => (
          <section key={s.sign_id} className="asset-block">
            <h4 className="section">
              Sign {s.sign_type_code ?? ""}
              {s.sign_removed_date && <span className="badge warn">removed {fmtDate(s.sign_removed_date)}</span>}
            </h4>
            <SignImages sign={s} urls={urls} error={error} />
            <dl className="fields">
              <Field k="Source sign ID" v={s.source_sign_id} />
              <Field k="Added" v={fmtDate(s.added_date)} />
              <Field k="Notes" v={s.sign_notes} />
            </dl>
            {s.policies.length === 0 && <div className="muted">No interpreted policy for the selected sign-reader job.</div>}
            {s.policies.map((row) => <SignPolicyView key={row.sign_policy_id} row={row} />)}
          </section>
        ))}
        {asset.meters.map((m) => (
          <section key={m.meter_policy_id} className="asset-block">
            <h4 className="section">Meter zone {m.name} <span className="badge">{m.role} of zone</span></h4>
            {m.policy && <PolicyBodyView policy={m.policy} />}
          </section>
        ))}
        {asset.features.map((f) => (
          <section key={f.feature_id} className="asset-block">
            <h4 className="section">{f.feature_type}</h4>
            {f.feature_description && <p className="desc">{f.feature_description}</p>}
          </section>
        ))}
      </div>
    </aside>
  );
}
