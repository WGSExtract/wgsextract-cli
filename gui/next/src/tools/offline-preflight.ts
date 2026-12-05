import { localPath } from "../guided/operations.ts";
import { message } from "../locale.ts";
import { groupedFields, pathField, type InputSchema, type Params } from "./schema.ts";

export function forceOffline(schema: InputSchema, params: Params) {
  if (Object.hasOwn(schema.properties, "network")) params.network = "off";
  if (Object.hasOwn(schema.properties, "allow_large_download")) params.allow_large_download = false;
  if (Object.hasOwn(schema.properties, "download")) params.download = false;
  return params;
}

export function nonLocalFields(schema: InputSchema, params: Params) {
  return Object.fromEntries(
    groupedFields(schema)
      .flatMap(({ fields }) => fields)
      .filter(
        (field) =>
          pathField(field) && [params[field.name]].flat().some((path) => typeof path === "string" && !localPath(path))
      )
      .map(({ name }) => [name, message("next.recipe.localPathsOnly")])
  );
}
