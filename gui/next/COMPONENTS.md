# Next desktop shell and components

The v2 mockups are the visual reference. `src/styles/v2-tokens.css` defines the
paper, navy rail, semantic colours, type scale, spacing and page widths. The
shell in `App.svelte` and `src/styles/shell.css` owns layout and navigation.

- Use the shell's standard 1360px width for Library, person pages and tools.
  Reference genomes, Reference data, Installed programs and the Genome viewer landing page
  use the 1440px inventory width. Settings, results and guided forms use the
  920px narrow width. An open viewer uses the available width. These widths
  include the gutters. `<main id="main">`
  is the scroll container; store offsets there, not on `window`.
- Use `.heading` for title, subtitle and optional actions, then
  `--section-gap` between sections and `--section-heading-gap` below headings.
  Add contextual parent links to the shell's `back` mapping instead of
  inserting a breadcrumb above the page title. Learn restores focus to that link
  on browser Back when the reader followed it. Use a generic computer label
  in the top bar; the actual hostname is disclosed only under Settings → About.
- Use `.sheet` for grouped content such as a form or table, not for empty
  states or standalone notes. Use `.settings-rows` for Settings groups with
  top rules but no enclosing border. Within a sheet, use `.sheet-rows` for
  direct-child hairlines, `.sheet-row` and `.sheet-row-main` for a label/body
  and trailing action, or `.sheet-pad` for padding. Use a native `.data-table` with scoped
  headings, `.num` for numbers, and a labelled `.table-scroll` region if
  the table can't reflow.
- Use `.ui-button` on a native button or link, with `data-kind="primary"` for
  the one ink action and `data-kind="quiet"` for tertiary actions. The default
  is outlined. `data-size="small"` fits dense rows. Use actual `disabled`
  buttons; set a link only when a valid navigation target exists.
- `Status.svelte` pairs a dot with visible words. Use `.tag` for neutral file
  types or builds, and `data-kind="plain"` for an understated filled chip.
  Reserve the helix for real progress and cyan/magenta for lineage.
- Use `routes/library/FileRow.svelte` for person, Library, and unassigned files.
  Keep identity first, then build, reference, size and format-specific facts.
  Put the readiness label and any reason together; keep file actions in the
  trailing group. A coverage measurement is a reference to the Coverage section,
  not the row's primary action. Use outlined buttons for repeated row actions;
  reserve the filled action for the section header or a single focused task.
- `Segmented.svelte` takes a label, a readonly list of `{ value, label }`,
  the current value and a `change` callback. Its radio group supports Tab,
  arrow keys, and disabled options. Use it for a few short choices; keep a
  select for a long list or a source picker. Use `.ui-switch` on a named
  checkbox for an on/off setting.
- `.sticky-actions` keeps a task summary and its actions above the bottom
  of main. Use it at the end of the page's flow, outside nested overflow
  containers; it spans the scrolling column while aligning to the page
  gutters. Don't put estimates in it unless the server reports them.

All Tools can share the sheets, row layout, tags, segments, and action bar
without changing preflight or consent. Learn can share the heading rhythm,
padded sheets, buttons, and tables; its history and deep links should continue
to use the main scroll container.
