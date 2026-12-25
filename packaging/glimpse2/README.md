# Native Windows GLIMPSE2

`recipe.yaml` builds upstream GLIMPSE **v2.1.0** (commit
`698e2b0b2248c55e3dd012de06adc7392967579a`), matching Bioconda's
`glimpse-bio>=2.1.0,<3`. It uses MSYS2 UCRT64 GCC, static Boost, SIMDe 0.8.2
headers and the same patched HTSlib as our native Windows tools. The shared
build helper checks that each executable imports only Windows system DLLs.
Phase requires AVX2/FMA, as upstream does; the other tools use x86-64-v2.

Every executable receives a UTF-8/longPathAware manifest. The build checks
that the manifest edit leaves executable code and data unchanged. It also
compares `GLIMPSE2_chunk` records with an ASCII-path control using a synthetic
panel and the public HG002 test genetic map under accented, Japanese/Cyrillic
and long paths. The indexed VCF in `tests/` contains no genotypes: it has 600
synthetic A/C variants on chr20 from position 10,000,001 at 500-base intervals,
each with `AC=1;AN=2`, compressed with `bgzip` and indexed with `tabix -p vcf`.
The other executables receive a `--help` smoke test and the binary comparison,
not the path/record comparison. Long paths require Windows long path support
to be enabled; UTF-8 paths require Windows 10 version 1903 or later.

The **Native GLIMPSE2** workflow builds the conda package, runs every tool's
`--help`, then installs it into a disposable CI checkout's Pixi environment.
Outside MSYS2, the HG002 fixture tests prepare several reference chunks, phase
the 1x BAM, ligate the chunks and check genotype concordance and output labels.
The Beagle fixture tests also exercise Windows OpenJDK and the pinned noarch jar.
No synthetic or duplicated fixture is needed.

To publish an update, dispatch the workflow from `main` with `target=win-64`
and a fresh release tag.
It publishes the tested win-64 package and the MSYS2 package
inventory as a prerelease, with SHA-256 in the release notes.

The recipe shares the GLIMPSE2 archive, SIMDe 0.8.2 and HTSlib 1.25 pins in
[`../windows/upstream.yaml`](../windows/upstream.yaml). Pass `--experimental`
to the pinned `rattler-build` when building the recipe directly.

`pixi.toml` currently pins `glimpse2-1` under
`[feature.imputation.target.win-64.dependencies]` by URL and SHA-256.
For a new release, update that pin and refresh only the imputation environment
in `pixi.lock`. CI Windows validates a fresh install of the published pin and
runs the complete HG002 imputation suite without skips. The build workflow
overrides the win-64 pin locally to test its newly built candidate instead.
Runtime commands validate dependencies and never install them.
