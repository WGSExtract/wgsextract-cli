## Fixes

- Memory preflight messages now distinguish a process or container allowance and Docker's memory from the computer's physical memory. When a run's minimum requirement exceeds that memory, the message asks for more memory instead of suggesting flags that cannot make it fit. Memory estimates and admission checks are unchanged ([#2965, capped memory diagnostics](https://github.com/WGSExtract/wgsextract-cli/issues/2965)).
