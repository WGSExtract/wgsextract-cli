# WGS Extract icons for the New UI

Original artwork for WGS Extract, drawn for the New UI (`gui/next`) to cover
genomics concepts that Lucide doesn't. Licensed under the MIT licence in
`gui/LICENSE`, like the rest of the `gui/` tree.

Rendered inline via `../WgseIcon.svelte` with the same props as
`@lucide/svelte` (`size`, `strokeWidth`, `class`, `aria-hidden`).

## Grammar

The icons sit beside `@lucide/svelte` icons, so they follow Lucide's rules
exactly:

- 24 × 24 `viewBox`, `stroke-width="2"`, `stroke-linecap="round"`,
  `stroke-linejoin="round"`, `fill="none"`, `stroke="currentColor"`. Copy the
  root `<svg>` element from an existing file unchanged.
- Keep strokes inside the 2-unit padding (coordinates 2 to 22).
- Keep strokes that aren't meant to join at least 2 units apart, so shapes
  don't merge at 16 px.
- Use plain `path`, `rect`, `circle` and `ellipse` elements, with no fills,
  transforms, opacity or dash arrays. Draw a dot as a zero-length path
  (`M12 18h.01`), as Lucide does.
- Rectangle corners use `rx` 1 to 2; capsules use half their width.
- Round coordinates to one or two decimals.
- Prefer one clear silhouette to detail. Check every icon at 16, 20 and 24 px
  on light and dark backgrounds, next to the Lucide icons it sits beside.
- Reuse shared motifs so the set reads as a family: the two-strand helix
  (`reference-genome`, `person-genome`), the outlined chromatid
  (`chromosome`, `y-chromosome`), and consensus rails (`cfasta`, `hfasta`). Compositions built on a Lucide
  shape (`reference-genome` on `book`, `person-genome` on `user-plus`,
  `yfull-upload` on `upload`) keep Lucide's outline geometry so they match
  their neighbours.

## Icons

| File                   | Concept                                                    |
| ---------------------- | ---------------------------------------------------------- |
| `genome.svg`           | Aligned reads: reference rail and BAM/CRAM pileup          |
| `chromosome.svg`       | Chromosome, autosomal DNA                                  |
| `y-chromosome.svg`     | Y chromosome, paternal line                                |
| `mtdna.svg`            | Mitochondrial DNA (a circular double helix), maternal line |
| `haplogroup.svg`       | Haplogroup tree with your branch circled                   |
| `reference-genome.svg` | Reference genome (book and helix)                          |
| `vcf.svg`              | Variants: VCF files and variant calling                    |
| `cfasta.svg`           | Consensus FASTA (cFASTA)                                   |
| `hfasta.svg`           | Haploid consensus (hFASTA)                                 |
| `fastq.svg`            | Unaligned raw sequencing reads (FASTQ)                     |
| `yfull-upload.svg`     | Send to YFull                                              |
| `microarray.svg`       | Microarray: sparse diploid genotype loci                   |
| `coverage.svg`         | Read depth and coverage                                    |
| `ancestry.svg`         | Ancestry and admixture                                     |
| `relatives.svg`        | Relatives (pedigree)                                       |
| `person-genome.svg`    | A person with their genome                                 |

Concepts kept on Lucide: Reference data uses `Database`, Phone access uses
`Smartphone`, Tools uses `Package`, and Jobs uses `ListTodo`.

The classic app's icons in `gui/resources/BuiltinIcons/wgse` are a separate
set with a 1.75 stroke; don't mix the two in one view.
