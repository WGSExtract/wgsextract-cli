# Activated-shell fixture

`pixi-dev-shell.json` contains the `PIXI_*` and `CONDA_*` variables exported
by Pixi 0.82.0's real Bash `shell-hook --environment dev --shell bash --frozen`,
then sourced in a clean Bash process. Only checkout and Pixi executable paths
are parameterized. PATH is host-dependent and is reconstructed by the caller.
The fixture includes both the older PROJECT and current WORKSPACE names.
