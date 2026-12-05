const kit = {
  ancestry_k7_component_a: 0.8,
  ancestry_k7_component_a_lower: 0.7,
  ancestry_k7_component_a_upper: 0.9,
  ancestry_k7_component_b: 0.2,
};
const genome = {
  ancestry_k7_component_a: 0.6,
  ancestry_k7_component_a_lower: 0.56,
  ancestry_k7_component_a_upper: 0.64,
  ancestry_k7_component_b: 0.4,
  ancestry_k12_component_c: 0.6,
  ancestry_k12_component_d: 0.4,
};

export function guidedAncestryBody(route, body) {
  if (!body || typeof body !== "object" || Array.isArray(body) || typeof body.input !== "string") return body;
  let metrics;
  if (route === "/v1/ops/qc/ancestry") {
    metrics = /\.(?:bam|cram|bcf|vcf(?:\.(?:gz|bgz))?)$/i.test(body.input) ? genome : kit;
  } else if (route === "/v1/ops/lineage/y-haplogroup") {
    metrics = { haplogroup: "R1b1", qc_score: 0.98 };
  } else if (route === "/v1/ops/lineage/mt-haplogroup") {
    metrics = { haplogroup: "H1", haplogroup_quality: 0.93 };
  } else {
    return body;
  }
  return { ...body, _mock: { hours: 0.001, metrics: { ...metrics, synthetic_preview: true } } };
}
