export function moveValue(values: readonly string[], index: number, offset: -1 | 1) {
  const output = [...values];
  const target = index + offset;
  if (index >= 0 && index < output.length && target >= 0 && target < output.length)
    [output[index], output[target]] = [output[target], output[index]];
  return output;
}

export function validPgsIds(values: string[]) {
  return (
    values.length > 0 && values.every((value) => /^PGS[0-9]{6}$/.test(value)) && new Set(values).size === values.length
  );
}
