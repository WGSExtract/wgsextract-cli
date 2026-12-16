import { desktopLocation } from "../desktop-location.ts";
import { activeLocale } from "../locale.ts";
import { describe, ApiError } from "../tools/api.ts";
import type { Draft, InputSchema } from "../tools/schema.ts";
import { disallowedForDrafts, disallowedForOperation, effectiveToolDrafts } from "../use-type.ts";
import { collectGuidedOptions, remainingOptionFields } from "./guided-options.ts";
import type { Parameters } from "./operations.ts";

// Mount the controller alongside the guided run, not inside the disclosure.
// A close/reopen must not remove parameters from an already checked request.
export function useGuidedOptions({
  op,
  slug,
  mode,
  enabled,
  curated,
  drafts,
  visible = () => true,
}: {
  op: string;
  slug: string;
  mode?: string;
  enabled: () => boolean;
  curated: () => readonly string[];
  drafts: () => Readonly<Record<string, Draft>>;
  visible?: (name: string) => boolean;
}) {
  let schema = $state.raw<InputSchema>();
  let status = $state<"loading" | "ready" | "missing" | "error">("loading");
  let retry = $state(0);
  const { useType } = desktopLocation();

  $effect(() => {
    if (!enabled() || schema || retry < 0) return;
    const controller = new AbortController();
    status = "loading";
    void describe(op, AbortSignal.any([controller.signal, AbortSignal.timeout(15_000)]))
      .then((description) => {
        if (description.op !== op || !description.params?.properties) throw new Error("Missing operation schema");
        if (!controller.signal.aborted) {
          schema = description.params;
          status = "ready";
        }
      })
      .catch((error: unknown) => {
        if (!controller.signal.aborted)
          status = error instanceof ApiError && error.status === 404 ? "missing" : "error";
      });
    return () => controller.abort();
  });

  const fields = $derived(
    schema ? remainingOptionFields(schema, op, slug, curated(), mode).filter(({ name }) => visible(name)) : []
  );
  const active = $derived.by(() => {
    const values = drafts();
    return Object.fromEntries(
      fields.flatMap(({ name }) => {
        const value = Object.hasOwn(values, name) ? values[name] : undefined;
        return value !== undefined ? ([[name, value]] as const) : [];
      })
    );
  });
  const validated = $derived.by(() => {
    if (!schema) return;
    const properties = Object.fromEntries(fields.map(({ name, schema }) => [name, schema]));
    return collectGuidedOptions(
      { properties, required: fields.filter(({ required }) => required).map(({ name }) => name) },
      op,
      active
    );
  });
  const opRestrictions = $derived(disallowedForOperation(op, useType(), activeLocale()));
  const restrictions = $derived(
    disallowedForDrafts(op, effectiveToolDrafts(schema, active), useType(), activeLocale())
  );
  const restricted = $derived(opRestrictions.length > 0 || Object.keys(restrictions).length > 0);

  return {
    op,
    get status() {
      return status;
    },
    get fields() {
      return fields;
    },
    get errors() {
      return validated?.errors;
    },
    get restrictions() {
      return restrictions;
    },
    get opRestrictions() {
      return opRestrictions;
    },
    retry() {
      retry += 1;
    },
    extend<T extends Parameters>(params: T | undefined): T | undefined {
      if (!params || restricted || (validated && Object.keys(validated.errors).length)) return;
      // Nonempty restored drafts must not be silently dropped before the schema loads.
      if (!schema && Object.values(drafts()).some((value) => typeof value === "boolean" || value.trim())) return;
      return { ...params, ...validated?.params };
    },
  };
}

export type GuidedOptions = ReturnType<typeof useGuidedOptions>;
