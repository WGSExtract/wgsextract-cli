# AI-isms ban list

Words and patterns that AI tools put into user-facing text and that WGS
Extract doesn't use. Agents check new text against this list, and **add an
entry whenever an owner or reviewer spots a new one**: one line, the
replacement, and where it was seen if useful. Terminology choices (which
term names a concept) live in [Terminology rules](terminology.md).

## Banned words and phrases

| Don't write | Write instead |
| --- | --- |
| proportion, proportions (ancestry) | Ancestral Roots (Admixture); *mixture* for the result |
| kit, DNA kit, DNA-test kit (as generic names for consumer microarray tests or files) | microarray test, microarray file (see [terminology](terminology.md)); keep established vendor product names, format names such as CombinedKit, and exact inputs such as `--kit` |
| autosomal test | microarray test |
| GRCh37 (hg19), GRCh37/hg19, hg19/GRCh37 (and the 38/hg38 forms) | the exact model, or the major build (see [reference genomes](terminology.md#reference-genomes)) |
| elevate, supercharge, unleash, empower, unlock, transform, streamline | say what it does |
| seamless, effortless, powerful, intuitive, cutting-edge, next-generation, robust | delete, or give the measurable fact |
| "It's not just X, it's Y" | say what it is |
| "Welcome back! Ready to…?" | the page title |

## Banned patterns

- **The app describing its own plumbing.** Don't put *job server*, *CLI*,
  *runtime*, *bundle*, *recipe*, op names (`call/small`), config keys or raw
  enum values (`illumina`, `ont`) in app text when referring to internal
  implementation. Describe the person's task and the fix. Use *preview* for
  an actual report, output or pedigree preview, and use Illumina or ONT when
  naming the sequencing platform. (Specialist CLI help and developer docs
  may name the CLI.)
- **Policy words on buttons.** Not *Run again offline* or *Verified
  offline*. State the privacy promise once, where it's relevant.
- **Hints that repeat their button**, and disabled buttons labelled with an
  instruction (*Select items to import*).
- **Decorative status.** No always-on badges or dots for normal states
  (*Active*, *Ready*, *Live*); show status only when it's exceptional.
- **Labels above headings** in small uppercase or monospace ("eyebrows").
- **Emoji** in headings, buttons, navigation or result text.
- **Placeholder telemetry**: *0 bytes*, *Unknown*, *—* shown where nothing is
  known. Hide the field instead.

## Adding an entry

Add the word or pattern, what to write instead, and, if it isn't obvious,
one line on why. Fix existing occurrences in the same PR, or link the issue
that will.
