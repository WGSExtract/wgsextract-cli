export function moveValue(values: readonly string[], index: number, offset: -1 | 1) {
  const output = [...values];
  const target = index + offset;
  const current = output[index];
  const swapped = output[target];
  if (current !== undefined && swapped !== undefined) {
    output[index] = swapped;
    output[target] = current;
  }
  return output;
}

export function validPgsIds(values: string[]) {
  return (
    values.length > 0 && values.every((value) => /^PGS[0-9]{6}$/.test(value)) && new Set(values).size === values.length
  );
}
