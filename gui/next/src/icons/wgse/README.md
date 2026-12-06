# WGS Extract icons for the New UI

Original artwork for WGS Extract, drawn for the New UI (`gui/next`) to cover
genomics concepts that Lucide doesn't. Licensed under GPL-3.0, the licence of
the WGS Extract project (see the repository's top-level `LICENSE`). The `gui/`
tree also carries an older MIT `LICENSE` from the imported GUI; these icons
aren't covered by it.

Status: design draft for owner review in #2192 (custom genomics icon set). The
icons aren't wired into the app yet. Names ending in `-a` and `-b` are
alternative drafts of one concept; once the owner picks one, keep it under the
plain name (for example `haplogroup.svg`) and delete the other.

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
  (`genome`), the outlined chromatid (`chromosome`, `y-chromosome`,
  `dfasta-a`) and the read with a one-sided barb (`reads-pileup`, `fastq`).
  Compositions built on a Lucide shape (`reference-genome` on `book`,
  `reference-data-a` on `database`, `person-genome` on `user-plus`,
  `yfull-upload-b` on `upload`, `tools` on `wrench`) keep Lucide's outline
  geometry so they match their neighbours.

## Icons

| File                                           | Concept                                                    |
| ---------------------------------------------- | ---------------------------------------------------------- |
| `genome.svg`                                   | Whole genome, DNA in general                               |
| `chromosome.svg`                               | Chromosome, autosomal DNA                                  |
| `y-chromosome.svg`                             | Y chromosome, paternal line                                |
| `mtdna.svg`                                    | Mitochondrial DNA (a circular double helix), maternal line |
| `haplogroup-a.svg`, `haplogroup-b.svg`         | Haplogroup tree with your branch circled                   |
| `reference-genome.svg`                         | Reference genome (book and helix)                          |
| `reference-data-a.svg`, `reference-data-b.svg` | Reference data store; annotation                           |
| `reads-pileup.svg`                             | Aligned reads: BAM and CRAM files                          |
| `fastq.svg`                                    | Raw reads: FASTQ files                                     |
| `vcf.svg`                                      | Variants: VCF files and variant calling                    |
| `dfasta-a.svg`, `dfasta-b.svg`                 | Diploid consensus (dFASTA)                                 |
| `yfull-upload-a.svg`, `yfull-upload-b.svg`     | Send to YFull                                              |
| `microarray.svg`                               | Microarray chip: DNA-test files                            |
| `coverage.svg`                                 | Read depth and coverage                                    |
| `ancestry.svg`                                 | Ancestry and admixture                                     |
| `relatives.svg`                                | Relatives (pedigree)                                       |
| `phone-access.svg`                             | Phone access (custom alternative to Lucide `Smartphone`)   |
| `jobs.svg`                                     | Running, queued and finished jobs                          |
| `tools.svg`                                    | Tools and programs                                         |
| `person-genome.svg`                            | A person with their genome                                 |

The classic app's icons in `gui/resources/BuiltinIcons/wgse` are a separate
set with a 1.75 stroke; don't mix the two in one view.
