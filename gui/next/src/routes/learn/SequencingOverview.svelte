<script lang="ts">
  import { message } from "../../locale.ts";

  // The whole journey in six steps. Each drawing fits a 150 × 84 box, shared by the wide and phone layouts.
  const steps = $derived([
    {
      art: "dna",
      title: message("next.ui.routes.sequencing.overview-dna"),
      note: message("next.ui.routes.sequencing.overview-dna-note"),
      next: message("next.ui.routes.sequencing.overview-library-prep"),
    },
    {
      art: "fragments",
      title: message("next.ui.routes.sequencing.overview-fragments"),
      note: message("next.ui.routes.sequencing.overview-fragments-note"),
      next: message("next.ui.routes.sequencing.overview-sequencing"),
    },
    {
      art: "sequencer",
      title: message("next.ui.routes.sequencing.overview-sequencer"),
      note: message("next.ui.routes.sequencing.overview-sequencer-note"),
      next: message("next.ui.routes.sequencing.overview-basecalling"),
    },
    {
      art: "reads",
      title: message("next.ui.routes.sequencing.overview-reads"),
      note: message("next.ui.routes.sequencing.overview-reads-note"),
      next: message("next.ui.routes.sequencing.overview-alignment"),
    },
    {
      art: "aligned",
      title: message("next.ui.routes.sequencing.overview-aligned"),
      note: message("next.ui.routes.sequencing.overview-aligned-note"),
      next: message("next.ui.routes.sequencing.overview-variant-calling"),
    },
    {
      art: "variants",
      title: message("next.ui.routes.sequencing.overview-variants"),
      note: message("next.ui.routes.sequencing.overview-variants-note"),
      next: "",
    },
  ] as const);
  type Art = (typeof steps)[number]["art"];

  // Wide layout: left to right, down, then back from right to left.
  const wide = $derived(
    steps.map((step, index) => ({
      ...step,
      x: 2 + 278 * (index < 3 ? index : 5 - index),
      y: index < 3 ? 48 : 252,
    }))
  );
  const narrow = $derived(steps.map((step, index) => ({ ...step, y: 45 + index * 140 })));

  const strand = (length: number, height: number, turn: number, phase: number) =>
    Array.from({ length: length / 2 + 1 }, (_, index) => {
      const y = height * Math.sin((index * 2 * 2 * Math.PI) / turn + phase);
      return `${index ? "L" : "M"}${index * 2} ${y.toFixed(1)}`;
    }).join(" ");
  const rungs = (length: number, height: number, turn: number) =>
    Array.from({ length: Math.floor(length / 8) }, (_, index) => {
      const x = index * 8 + 4;
      const y = height * Math.sin((x * 2 * Math.PI) / turn);
      return `M${x} ${y.toFixed(1)} V${(-y).toFixed(1)}`;
    }).join(" ");

  const fragments = [
    { x: 4, y: 16, angle: -8 },
    { x: 84, y: 8, angle: 14 },
    { x: 46, y: 42, angle: -4 },
    { x: 2, y: 62, angle: 12 },
    { x: 92, y: 74, angle: -16 },
  ];
  // Overlapping pieces of GATCACAGGTCTATCACC; two carry G in place of the seventh letter, A.
  const sequences = ["GATCACAGGTCT", "TCACGGGTCTAT", "CACAGGTCTATC", "CGGGTCTATCAC"];
  // Half the reads over each variant carry it, and the depth profile counts these same reads.
  const readLength = 60;
  // Sorted by start, but unevenly spaced: DNA breaks at random places.
  const alignedReads = [
    { x: 0 },
    { x: 6 },
    { x: 26, snp: true },
    { x: 42, deletion: true },
    { x: 48, snp: true },
    { x: 72, deletion: true },
    { x: 90 },
  ];
  const depth = Array.from({ length: 75 }, (_, index) => {
    const x = index * 2;
    return { x, reads: alignedReads.filter((read) => read.x <= x && x < read.x + readLength).length };
  });
</script>

{#snippet helix(length: number, height: number, turn: number)}
  <path d={rungs(length, height, turn)} class="dg-rung"></path>
  <path d={strand(length, height, turn, 0)} class="dg-helix"></path>
  <path d={strand(length, height, turn, Math.PI)} class="dg-helix"></path>
{/snippet}

{#snippet drawing(art: Art)}
  {#if art === "dna"}
    <g transform="translate(3 42)">{@render helix(144, 20, 96)}</g>
  {:else if art === "fragments"}
    {#each fragments as fragment (fragment.x)}
      <g transform="translate({fragment.x} {fragment.y}) rotate({fragment.angle})">{@render helix(48, 5, 32)}</g>
    {/each}
  {:else if art === "sequencer"}
    <path d="M36 78 V83 M114 78 V83" class="dg-ring"></path>
    <rect x="22" y="4" width="106" height="74" rx="6" class="dg-organelle"></rect>
    <rect x="31" y="13" width="52" height="34" rx="3" class="dg-emphasis"></rect>
    <path d="M36 38 L42 38 L46 21 L50 38 L55 38 L59 28 L63 38 L68 38 L72 19 L76 38 L78 38" class="dg-trace"></path>
    <path d="M92 4 V78" class="dg-line"></path>
    <rect x="99" y="28" width="22" height="6" rx="3" class="dg-series-a"></rect>
    <path d="M31 58 H83 M31 66 H83" class="dg-line"></path>
  {:else if art === "reads"}
    {#each sequences as sequence, index (sequence)}
      <text x="75" y={16 + index * 21} class="dg-center dg-base dg-sequence">{sequence}</text>
    {/each}
  {:else if art === "aligned"}
    {#each depth as column (column.x)}
      <rect x={column.x} y={20 - column.reads * 4} width="2.2" height={column.reads * 4} class="dg-depth"></rect>
    {/each}
    <path d="M0 24 H150" class="dg-line"></path>
    {#each alignedReads as read, index (read.x)}
      {@const y = 30 + index * 8}
      {#if read.deletion}
        <path d="M{read.x} {y + 2.5} H{read.x + readLength}" class="dg-line"></path>
        <rect x={read.x} {y} width={95 - read.x} height="5" class="dg-series-a"></rect>
        <rect x="99" {y} width={read.x + readLength - 99} height="5" class="dg-series-a"></rect>
      {:else}
        <rect x={read.x} {y} width={readLength} height="5" class="dg-series-a"></rect>
      {/if}
      {#if read.snp}<rect x="80" y={y - 1} width="5" height="7" class="dg-series-b"></rect>{/if}
    {/each}
  {:else}
    <rect x="1" y="4" width="148" height="76" rx="5" class="dg-emphasis"></rect>
    <path d="M1 29 H149 M1 54 H149" class="dg-line"></path>
    {#each [["POS", "REF", "ALT"], ["1081", "A", "G"], ["1097", "CT", "C"]] as row, index (row[0])}
      <text x="12" y={21 + index * 25} class="dg-small" class:dg-base={index === 0}>{row[0]}</text>
      <text x="82" y={21 + index * 25} class="dg-small dg-center" class:dg-base={index === 0}>{row[1]}</text>
      <text x="124" y={21 + index * 25} class="dg-small dg-center dg-base">{row[2]}</text>
    {/each}
  {/if}
{/snippet}

<figure class="v2-section v2-diagram" data-diagram="sequencing-overview">
  <svg
    viewBox="0 0 360 864"
    width="360"
    height="864"
    class="dg-narrow"
    role="img"
    aria-labelledby="v2-diagram-17-title"
    aria-describedby="v2-diagram-17-desc"
    focusable="false"
  >
    <title id="v2-diagram-17-title">{message("next.ui.routes.sequencing.overview-title")}</title>
    <desc id="v2-diagram-17-desc">{message("next.ui.routes.sequencing.overview-description")}</desc>
    <text x="18" y="27" class="dg-heading">{message("next.ui.routes.sequencing.overview-title")}</text>
    {#each narrow as step (step.art)}
      <rect x="18" y={step.y} width="324" height="100" rx="5" class="dg-panel"></rect>
      <text x="30" y={step.y + 45} class="dg-heading">{step.title}</text>
      <text x="30" y={step.y + 65} class="dg-small dg-muted">{step.note}</text>
      <g transform="translate(182 {step.y + 8})">{@render drawing(step.art)}</g>
      {#if step.next}
        <path d="M47 {step.y + 106} v28 m-4 -5 l4 5 l4 -5" class="dg-line"></path>
        <text x="59" y={step.y + 125}>{step.next}</text>
      {/if}
    {/each}
  </svg>
  <svg
    viewBox="0 0 720 406"
    width="720"
    height="406"
    class="dg-wide"
    role="img"
    aria-labelledby="v2-diagram-18-title"
    aria-describedby="v2-diagram-18-desc"
    focusable="false"
  >
    <title id="v2-diagram-18-title">{message("next.ui.routes.sequencing.overview-title")}</title>
    <desc id="v2-diagram-18-desc">{message("next.ui.routes.sequencing.overview-description")}</desc>
    <text x="2" y="28" class="dg-heading">{message("next.ui.routes.sequencing.overview-title")}</text>
    {#each wide as step, index (step.art)}
      <rect x={step.x} y={step.y} width="160" height="150" rx="5" class="dg-panel"></rect>
      <text x={step.x + 80} y={step.y + 24} class="dg-center dg-step">{step.title}</text>
      <text x={step.x + 80} y={step.y + 43} class="dg-center dg-small dg-muted">{step.note}</text>
      <g transform="translate({step.x + 5} {step.y + 56})">{@render drawing(step.art)}</g>
      {#if index < 2}
        <text x={step.x + 219} y={step.y + 66} class="dg-center dg-label">{step.next}</text>
        <path d="M{step.x + 168} {step.y + 80} h102 m-6 -5 l6 5 l-6 5" class="dg-line"></path>
      {:else if index === 2}
        <text x={step.x + 68} y={step.y + 182} class="dg-end dg-label">{step.next}</text>
        <path d="M{step.x + 80} {step.y + 157} v40 m-5 -6 l5 6 l5 -6" class="dg-line"></path>
      {:else if step.next}
        <text x={step.x - 59} y={step.y + 66} class="dg-center dg-label">{step.next}</text>
        <path d="M{step.x - 8} {step.y + 80} h-102 m6 -5 l-6 5 l6 5" class="dg-line"></path>
      {/if}
    {/each}
  </svg>
  <figcaption>
    <strong>{message("next.ui.routes.sequencing.overview-illustration")}</strong>
    {message("next.ui.routes.sequencing.overview-caption")}
  </figcaption>
</figure>

<style>
  .dg-label {
    font-size: 14px;
  }
  .dg-step {
    font-size: 15px;
    font-weight: 650;
  }
  .v2-diagram .dg-sequence {
    font-family: var(--font-mono);
    font-size: 15px;
    letter-spacing: 1.5px;
  }
  .dg-depth {
    fill: var(--v2-s1);
    opacity: 0.45;
  }
  .dg-trace {
    fill: none;
    stroke: var(--c-primary);
    stroke-width: 1.5;
    stroke-linejoin: round;
  }
</style>
