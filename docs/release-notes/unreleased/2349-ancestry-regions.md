## New
- `ancestry admixture` (Ancestral Roots) has a third view, **Regions**: shares of
  58 named regions, such as Nigerian, British and Irish, Finnish, Sardinian,
  Levantine, South Indian, Japanese, Tibetan, South Arabian, Mongolian or
  Indigenous Amazonian, beside K=7 and K=12.
  It comes from a second, optional reference file that `ref ancestry --install`
  and `--download` now fetch too; without it, runs give K=7 and K=12 as before.
- The personal report lists the regional shares in a **Regions** table, and
  `ref status` shows whether the regional file is installed; `--verify-resource
  ancestry` checks it against its pin when it is there.
