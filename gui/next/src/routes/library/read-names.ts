const fastqExt = /\.(?:(?:fastq|fq)(?:\.(?:gz|bgz|bgzf|bz2))?|fastq\.ora)$/i;
const explicitMate = /(?<![^._-])(?:r|read)([12])(?![^._-])/gi;
const trailingMate = /(?<![^._-])([12])(?:[._-]\d{3})?$/;

// Filename hints only: preserve run/lane/chunk tokens, not content validation.
export function fastqReadName(
  name: string
): { side: 1 | 2; family: string; extension: string; label: string } | undefined {
  const extension = fastqExt.exec(name)?.[0] ?? "";
  const stem = name.slice(0, name.length - extension.length);
  const explicit = [...stem.matchAll(explicitMate)].at(-1);
  const trailing = trailingMate.exec(stem);
  const explicitEnd = explicit ? explicit.index + explicit[0].length : 0;
  const gap = trailing ? stem.slice(explicitEnd, trailing.index) : "";
  const chunk = explicit && trailing && /^[._-]$/.test(gap);
  const useTrailing = trailing && !chunk;
  const raw = useTrailing ? trailing[1] : explicit?.[1];
  const side = raw === "1" ? 1 : raw === "2" ? 2 : undefined;
  if (!side) return;
  const repeated = useTrailing && explicit?.[1] === raw && /^(?:[._-]\d{3})?_val_$/i.test(gap);
  const positions = useTrailing ? [trailing.index] : [explicitEnd - 1];
  if (repeated) positions.unshift(explicitEnd - 1);
  let family = "";
  let label = "";
  for (let i = 0; i < stem.length; i++) {
    const char = stem[i];
    if (!positions.includes(i)) {
      family += char;
      label += char;
      continue;
    }
    const tokenStart = Math.max(...[".", "_", "-"].map((sep) => stem.lastIndexOf(sep, i - 1))) + 1;
    const token = stem.slice(tokenStart, i);
    const explicitToken = /^(r|read)$/i.test(token) ? token : "";
    if (explicitToken) family = family.slice(0, -explicitToken.length) + explicitToken.toLowerCase();
    family += "#";
    label += `1/${explicitToken}2`;
  }
  return { side, family, extension: extension.toLowerCase(), label: label + extension };
}

// Keep mismatches in the bucket: they can be literal mates of either member.
export function numericRepeat(read: NonNullable<ReturnType<typeof fastqReadName>>) {
  if (!read.extension) return;
  const match = /^(.+)[._-]([12])(?:[._-]\d{3})?_val_#$/i.exec(read.family);
  const prefix = match?.[1];
  if (!prefix || /(?:^|[._-])(?:r|read)[12]$/i.test(prefix)) return;
  const digit = prefix.length + 1;
  return {
    family: read.family.slice(0, digit) + "#" + read.family.slice(digit + 1),
    matches: read.family[digit] === String(read.side),
    label: read.label.slice(0, digit) + "1/2" + read.label.slice(digit + 1),
  };
}
