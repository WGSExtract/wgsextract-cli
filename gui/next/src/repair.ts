export interface RepairHint {
  op:
    "bam/index" | "bam/sort" | "vcf/index" | "vcf/bgzf" | "vcf/sort" | "ref/index" | "ref/library-list" | "ref/library";
  path: string;
  params: Record<string, string | boolean>;
  requires_consent?: true;
}
