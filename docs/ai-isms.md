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
one line on why. When the entry can be checked mechanically, also add or
update it in the rule block below so `scripts/check_terminology.py` enforces
it (see [automated check and periodic re-audit](terminology.md#automated-check-and-periodic-re-audit)).
Fix existing occurrences in the same PR, or link the issue that will.

<details>
<summary>Machine-readable lint rules</summary>

```json ai-isms-rules
[
  {
    "id": "ai-marketing-verbs",
    "pattern": "\\b(?:elevat(?:e|es|ed|ing)|supercharg(?:e|es|ed|ing)|unleash(?:es|ed|ing)?|empower(?:s|ed|ing)?|unlock(?:s|ed|ing)?|transform(?:s|ed|ing)?|streamlin(?:e|es|ed|ing))\\b",
    "ignore_case": true,
    "english_only": true,
    "scopes": ["gui-strings", "cli-help", "docs", "site"],
    "replacement": "say what it does"
  },
  {
    "id": "ai-marketing-adjectives",
    "pattern": "\\b(?:seamless(?:ly)?|effortless(?:ly)?|powerful|intuitive|cutting-edge|next-generation|robust)\\b",
    "ignore_case": true,
    "english_only": true,
    "scopes": ["gui-strings", "cli-help", "docs", "site"],
    "exclude_patterns": [
      "\\bnext-generation\\s+sequencing\\b"
    ],
    "replacement": "delete, or give the measurable fact"
  },
  {
    "id": "ai-contrast-formula",
    "pattern": "\\b(?:it['’]?s|it\\s+is)\\s+not\\s+just\\b[^.!?\\n]{1,100}\\bit['’]?s\\b",
    "ignore_case": true,
    "english_only": true,
    "scopes": ["gui-strings", "cli-help", "docs", "site"],
    "replacement": "say what it is"
  },
  {
    "id": "ai-chatty-opener",
    "pattern": "\\bwelcome\\s+back\\b|\\bready\\s+to\\b[^.!?\\n]{0,60}\\?",
    "ignore_case": true,
    "english_only": true,
    "scopes": ["gui-strings", "cli-help", "docs", "site"],
    "replacement": "use the page title or state the task directly"
  },
  {
    "id": "app-plumbing-terms",
    "pattern": "\\b(?:CLI|[Jj]ob\\s+server|[Rr]untime|[Bb]undle|[Rr]ecipes?)\\b",
    "ignore_case": false,
    "scopes": ["gui-strings"],
    "replacement": "describe the person's task instead of internal app plumbing",
    "note": "Applies to GUI app strings only; real preview features are allowed."
  },
  {
    "id": "app-plumbing-raw-enum",
    "pattern": "(?<![-\\w])(?:illumina|ont)(?![-\\w])",
    "ignore_case": false,
    "english_only": true,
    "scopes": ["gui-strings"],
    "replacement": "use platform labels Illumina or ONT, not raw enum values"
  },
  {
    "id": "app-plumbing-op-name",
    "pattern": "(?<![-\\w/])\\b(?:vcf|bam|raw|ref|qc|call|reads|extract|ancestry|health|annotate|lineage|consensus|microarray|methylation|cohort|pet|panel|report)/[a-z][a-z0-9_-]+\\b",
    "ignore_case": false,
    "scopes": ["gui-strings"],
    "exclude_patterns": [
      "\\bcall/no-call\\b"
    ],
    "replacement": "use the plain task name instead of an internal op name"
  },
  {
    "id": "policy-button-offline",
    "pattern": "\\b(?:run\\s+again|verified)\\s+offline\\b",
    "ignore_case": true,
    "english_only": true,
    "scopes": ["gui-strings"],
    "replacement": "state the privacy promise once, not on buttons"
  },
  {
    "id": "emoji-in-ui",
    "pattern": "[\\U0001F300-\\U0001FAFF\\u2600-\\u27BF]",
    "ignore_case": false,
    "scopes": ["gui-strings"],
    "replacement": "remove emoji from UI text"
  }
]
```

</details>
