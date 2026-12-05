const inlineTypes = new Map([
    [".html", "text/html; charset=utf-8"], [".htm", "text/html; charset=utf-8"],
    [".svg", "image/svg+xml"], [".png", "image/png"],
    [".jpg", "image/jpeg"], [".jpeg", "image/jpeg"],
    [".gif", "image/gif"], [".webp", "image/webp"], [".pdf", "application/pdf"],
    ...[".txt", ".log", ".json", ".tsv", ".csv", ".vcf", ".bed", ".md"].map(
        (extension): [string, string] => [extension, "text/plain; charset=utf-8"],
    ),
]);

export function inlineType(name: string, size: number) {
    const extension = /\.[a-z0-9]+$/i.exec(name)?.[0].toLowerCase();
    return extension && size <= 16 * 1024 ** 2 ? inlineTypes.get(extension) : undefined;
}

export function systemOpenable(name: string) {
    return !!inlineType(name, 0) || /\.(?:bam|cram|vcf|bed|gz|zip|parquet)$/i.test(name);
}
