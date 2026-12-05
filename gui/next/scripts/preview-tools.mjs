// Translate the pinned v2 fixture to the server shapes used by Next.
const bytes = (gb) => (typeof gb === "number" ? Math.round(gb * 1e9) : null);

const groupNames = {
  essentials: "Essentials",
  aligner: "Aligner",
  resources: "Resources",
  options: "Options",
};
const fieldGroups = {
  input: "essentials",
  inputs: "essentials",
  ref: "essentials",
  format: "essentials",
  aligner: "aligner",
  platform: "aligner",
  preset: "aligner",
  gpu: "aligner",
  outdir: "resources",
  threads: "resources",
  memory: "resources",
};
const fieldLabels = { input: "Input file", ref: "Reference", outdir: "Output folder", threads: "CPU threads" };

function property(name, field, required) {
  return {
    type: field.nullable ? [field.type, "null"] : field.type,
    description: field.about,
    default: field.default,
    enum: field.enum,
    format: field.path ? "path" : undefined,
    items: field.items ? { type: field.items, format: field.path ? "path" : undefined } : undefined,
    "x-ui-label": fieldLabels[name],
    "x-ui-group": fieldGroups[name] ?? (required ? "essentials" : "options"),
    "x-ui-advanced": !required && !(name in fieldGroups),
  };
}

export function formatToolResponse(method, path, result) {
  if (result.status !== 200) return result;
  const { body } = result;
  if (method === "GET" && path.startsWith("/v1/ops/")) {
    const spec = globalThis.WGSMSchema.ops[body.op];
    if (spec)
      return {
        ...result,
        body: {
          ...body,
          params: {
            type: "object",
            properties: Object.fromEntries(
              Object.entries(spec.fields).map(([name, field]) => [
                name,
                property(name, field, spec.required.includes(name)),
              ])
            ),
            required: spec.required,
            additionalProperties: false,
            "x-ui-groups": Object.entries(groupNames).map(([id, label]) => ({ id, label })),
          },
        },
      };
  }
  if (method === "GET" && path === "/v1/system") {
    return {
      ...result,
      body: {
        architecture: body.arch,
        logical_cpus: body.cores,
        memory_bytes: bytes(body.ram_gb),
        gpu: body.gpu?.kind === "metal" ? "Metal" : body.gpu?.kind === "nvidia" ? "NVIDIA" : null,
      },
    };
  }
  if (method === "POST" && path === "/v1/estimate") {
    return {
      ...result,
      body: {
        ready: true,
        diagnostics: [],
        steps: body.steps.map(({ name }) => name),
        memory_bytes: bytes(body.memory_gb),
        output_bytes: bytes(body.disk.reduce((sum, disk) => sum + disk.need_gb - disk.temp_gb, 0)),
        temp_bytes: bytes(body.disk.reduce((sum, disk) => sum + disk.temp_gb, 0)),
        download_bytes: body.download_bytes,
        uncertainty: ["Preview estimates use example files and do not read this computer’s data."],
      },
    };
  }
  return result;
}
