export function sexIconName(value?: string): "mars" | "venus" | undefined {
  switch (value?.trim().toLowerCase()) {
    case "male":
      return "mars";
    case "female":
      return "venus";
    default:
      return undefined;
  }
}
