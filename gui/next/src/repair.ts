export interface RepairHint {
  op:
    | "reads/index"
    | "reads/sort"
    | "vcf/index"
    | "vcf/compress"
    | "vcf/sort"
    | "ref/index"
    | "ref/library-list"
    | "ref/library";
  path: string;
  params: Record<string, string | boolean>;
  requires_consent?: true;
}
