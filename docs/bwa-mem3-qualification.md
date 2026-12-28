# bwa-mem3 qualification

`scripts/bwa_mem3_qualification.py` maps the same read pairs with
bwa-mem3, BWA-MEM2 and BWA, then compares every SAM record and, when
given truth files, the variant calls. It never fetches inputs. bwa-mem3
stays Experimental until a full genome passes (#3052).

| Mode | Command |
| --- | --- |
| `mem3` | `bwa-mem3 mem` |
| `mem3-as-mem2` | `bwa-mem3 mem --compat=bwa-mem2` |
| `mem3-as-bwa` | `bwa-mem3 mem --compat=bwa-mem` |
| `compact-as-bwa` | `wgse-bwa-mem3-compact mem --compat=bwa-mem` |
| `mem2` | `bwa-mem2 mem` |
| `bwa` | `bwa mem` |

## What it compares

- **Records.** `records_sha256` covers every alignment line in input order,
  with all tags. `sam_sha256` also covers the header, without `@PG`; it is
  the hash used by `native/bench` and the
  [compact build's measurements](../native/bwa-mem3/compact/README.md).
- **Differences.** Where the hashes differ, records are paired by read and
  mate, and each differing field or tag is counted. Two tags are left out
  where only one side writes them: `HN` (bwa-mem3's own) and `MQ` (absent
  from BWA-MEM2). `result.json` keeps the first 20 examples.
- **Calls.** bcftools with the default caller's SNP and indel settings,
  scored by position and allele inside the truth BED, not by genotype.
  Calling and scoring cover chr1 through chr22 by default. With `--region`,
  both use only the requested intervals.
  Duplicates are not marked. A slice calls every distinct record set. A full
  run calls once for modes whose records agree in all columns before the
  tags.

## Run it

Start with two slices of 1–2% of the reads: whole-genome pairs for run time
and memory, and one region at full depth for calls. Extract the region's
pairs from a public 30x BAM with `samtools view`, `collate` and `fastq`.

```sh
common=(--bwa "$(command -v bwa)" --bwa-mem2 "$(command -v bwa-mem2)"
  --bwa-mem3 "$mem3" --compact "$compact" --index "$ref/hs38.fa"
  --pins pins.sha256 --threads 16 --lease --notify "$agent")
truth=(--fasta hs38.fa.gz --truth-vcf "$truth_vcf" --truth-bed "$truth_bed")

python -m scripts.bwa_mem3_qualification slice "${common[@]}" \
  --r1 5m_R1.fastq.gz --r2 5m_R2.fastq.gz --pairs 5000000 --output out/mem3/sizing
python -m scripts.bwa_mem3_qualification slice "${common[@]}" "${truth[@]}" \
  --r1 chr20_R1.fastq.gz --r2 chr20_R2.fastq.gz --pairs 3866702 \
  --region chr20:10000001-40000000 --output out/mem3/depth
python -m scripts.bwa_mem3_qualification full "${common[@]}" "${truth[@]}" \
  --r1 HG002_R1.fastq.gz --r2 HG002_R2.fastq.gz --pairs 355791257 \
  --slice-from out/mem3/sizing --slice-from out/mem3/depth --output out/mem3/full
```

`pins.sha256` has `sha256sum` lines for every index file, read file and
truth file. Include the FASTA's `.fai` and any `.gzi`, and the truth VCF's
index (`.csi` takes precedence over `.tbi`). The driver refuses an input
without a matching pin. The index
pins are in `native/bench/data.tsv`. `plan.json` records the checked SHA-256 of
every input, so an output directory can't be resumed after an input and its pin
change.

The full run refuses to start unless both slices passed with the same
mappers, modes, threads, batch size, and index and reference contents: one of
whole-genome pairs, run without `--region`, and one of a region's pairs, run
with `--region` and the truth files. One slice can't stand for both, and they
must map different reads.
It follows the [long-run rules](developer_setup.md#long-run-benchmark-drivers):
rerun the same command to resume after a failure. Finished steps are kept.

`--lease` runs each step under its own `agent-coord` lease, sized from the
index files the mapper loads. With hs38 and `-K 100000000` that is about
15 GiB for bwa-mem3, 20 GiB for BWA-MEM2, and 10–11 GiB each for the compact
build and BWA. Use `--mode` to leave out mappers that do not fit. Every mode
that runs must have another to be compared with, or the driver refuses:
`mem3-as-mem2` needs BWA-MEM2 or BWA.
