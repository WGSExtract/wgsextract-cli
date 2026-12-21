import ancestryRaw from "./wgse/ancestry.svg?raw";
import chromosomeRaw from "./wgse/chromosome.svg?raw";
import coverageRaw from "./wgse/coverage.svg?raw";
import cfastaRaw from "./wgse/cfasta.svg?raw";
import fastqRaw from "./wgse/fastq.svg?raw";
import genomeRaw from "./wgse/genome.svg?raw";
import haplogroupRaw from "./wgse/haplogroup.svg?raw";
import hfastaRaw from "./wgse/hfasta.svg?raw";
import microarrayRaw from "./wgse/microarray.svg?raw";
import mtdnaRaw from "./wgse/mtdna.svg?raw";
import personGenomeRaw from "./wgse/person-genome.svg?raw";
import referenceGenomeRaw from "./wgse/reference-genome.svg?raw";
import relativesRaw from "./wgse/relatives.svg?raw";
import vcfRaw from "./wgse/vcf.svg?raw";
import yChromosomeRaw from "./wgse/y-chromosome.svg?raw";
import yfullUploadRaw from "./wgse/yfull-upload.svg?raw";
import { parseWgseSvg, type SvgPrimitive, type WgseIconName } from "./wgse-icons.ts";

export type { SvgPrimitive, WgseIconName };

export const wgseIconElements: Readonly<Record<WgseIconName, readonly SvgPrimitive[]>> = {
  ancestry: parseWgseSvg(ancestryRaw),
  chromosome: parseWgseSvg(chromosomeRaw),
  coverage: parseWgseSvg(coverageRaw),
  cfasta: parseWgseSvg(cfastaRaw),
  fastq: parseWgseSvg(fastqRaw),
  genome: parseWgseSvg(genomeRaw),
  haplogroup: parseWgseSvg(haplogroupRaw),
  hfasta: parseWgseSvg(hfastaRaw),
  microarray: parseWgseSvg(microarrayRaw),
  mtdna: parseWgseSvg(mtdnaRaw),
  "person-genome": parseWgseSvg(personGenomeRaw),
  "reference-genome": parseWgseSvg(referenceGenomeRaw),
  relatives: parseWgseSvg(relativesRaw),
  vcf: parseWgseSvg(vcfRaw),
  "y-chromosome": parseWgseSvg(yChromosomeRaw),
  "yfull-upload": parseWgseSvg(yfullUploadRaw),
};
