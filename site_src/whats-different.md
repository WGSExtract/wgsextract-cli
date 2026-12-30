---
output: about.html
description: 'The major changes between WGSExtract v4/v5 and the v6 desktop app and CLI.'
heading: 'WGSExtract v4/5 to v6 Major Changes'
lede: 'What changed between the WGSExtract v4 and v5 releases and the new v6 desktop app and CLI.'
---
::: section
::: wrap
## How we got here

We started with the application that we have all known and loved since 2019, and greatly extended it.

First, we polished off the CLI from the old program, something we had wanted to do for years so the tool could run on a server driven by scripts. Then we stripped out and rebuilt the GUI, which we had been slowly pulling apart. Finally, we used AI coding tools to rewrite the tool, put it in GitHub for revision control, and added test cases to verify that everything works. The CLI-only back-end is still called `wgsextract`. The new front-end is the App.

Next, we experimented with different front-ends and universal installers. We settled on WebUI and Tauri for the GUI. For the back-end, Pixi replaces the various package managers on the different platforms (MacPorts, Homebrew, Bioconda and so on).

Coming from v4? The [migration guide](https://github.com/WGSExtract/wgsextract-cli/blob/main/docs/migrating-from-v4.md) maps each v4 button to its new page and command, and lists the changed defaults and the few v4 features that are not yet equivalent.

## Three front ends

- **The new UI** is the default, and where Mac has focused.
- **The Classic UI** is closer to the program you knew, and where Randy focuses. You can switch between the two while the App is running.
- **The CLI** gives the most complete access to everything the back-end can do.

All the new tools and options crowded the GUI, so we added Basic and Advanced modes. Basic brings back the tool you knew, with many automatic steps behind the scenes to keep simple tasks simple. A few items there are from v5, which was never really released. Advanced shows the new features and the options to refine how each tool behaves.

The App is in English, German, French and Brazilian Portuguese, the same four languages as before. AI keeps the translations complete, so adding another is not much trouble. The documentation is only in English at the moment.

The UI talks to the back-end through an API, so the two can run on different machines. For the moment we are mostly focusing on using a single machine.

## Running tasks and reading results

Probably the biggest operational change is that the GUI no longer blocks. You can run several tasks in parallel without starting multiple copies of the software. The separate, continuously scrolling command window is gone too. Each task captures its own output, which is hidden by default but easy to bring back into view.

Instead of screen captures, results and reports are saved as HTML files that you can view, send or print, and the App opens them when they finish. The back-end also writes JSON for use in scripts. As before, if a tool was already run and its input files have not changed, you simply see the existing result.

When there is a problem, you can report it from the App. It can capture the command output and prepare a GitHub issue for you. AI agents continuously work on the GitHub Issues page in the background.

## A library for each person's files

My Genomes is a library with one entry per person tested, and it can scan your folders to fill itself in. It tries to tell the lab's original files from the ones that we or other tools generate, and to keep the originals from being overwritten or deleted. If the automation gets it wrong, you can fine-tune the catalog.

Select a library entry and most tools fill in the right file for you as you move around. This works best when each person's files are in their own folder, with microarray files kept together with the WGS results. Several people's files in one folder can still work.

## Start from any file

We are working to make everything run from any of your files: microarray, VCF or gVCF, and consensus FASTA (cFASTA). BAM and CRAM files work too, by creating one of the others first if it is not found.

The cFASTA comes from a spec we wrote some five years ago and have finally implemented: a diploid, consensus multi-FASTA. Think of it like a compact microarray file for 30x WGS results, where all the processing has been done and you are left with the final, easily determined results. It is still mapped to a reference genome, but is a lot easier to exchange with outside tools. We hope the market recognizes this and adopts it as well.

**If you have WGS results, create the gVCF and cFASTA first.** They are the best starting point for most analyses and reports, and the cFASTA is the quickest.

Microarray files and low-coverage BAMs lose a lot of accuracy, so many tools warn you when you use one. You can also impute them, which fills in likely genotypes from a reference panel. Imputed genotypes are estimates and work better for common variants than for rare ones.

We are also working to have every tool accept Build 37, Build 38 and T2T-CHM13v2 files, so that you can keep just one as your primary. Some tools and datasets do not cover all three yet, CHM13 in particular.

## Checking and microarray files

A big, still unique feature of this tool is checking the validity of the files you received from the testing lab. That continues to expand as the need is found, and the tool still adapts to the nuances of the different labs, sequencers and processing tools.

The microarray file generator is the next most used feature, and still mostly unique. So much of the market works from those files and not the fuller WGS results. We did a lot of cleanup, added more target formats and improved the quality. Generated files should better match the chip results that come back from a lab, including the lab's mistakes, rather than what "should be" correct. A genetically accurate mode is coming to better document the actual results.

Microarray files are now an equal partner in the tool, with analysis, characterization and more manipulation of both lab files and the ones generated here.

## Ancestry and genealogy

Almost all the sites that accepted microarray files for genetic genealogy have closed up, so we now support more of this ourselves.

- **Ancestral Roots (Admixture)** compares you with reference populations at three levels: 7 continental groups, 12 sub-continental groups and 37 regions. It can also paint your chromosomes by continental group. Painting by sub-continental group is nearly ready, and painting by region is in progress.
- **Y and mitochondrial haplogroups** use updated versions of Yleaf and Haplogrep. They cover the trees we have found that are available and allow it: YFull, FamilyTreeDNA, ISOGG and TheYtree for Y; PhyloTree, YFull and FamilyTreeDNA's Mitotree for mtDNA.
- **Y-STRs** are generated for the FamilyTreeDNA Y-12 to Y-111 markers, to the extent your reads allow.

## Health and variants

- **Health reports** include pharmacogenomics (how you may respond to medicines), polygenic scores (PRS/PGS), HLA typing and repeat expansions. They are for research and education, not diagnosis.
- **Variant calling** offers several tools for SNPs and InDels, and a few for CNVs and SVs.
- **VCF annotation** goes well beyond the rsIDs that so many want. You can add 12 sources, such as ClinVar, gnomAD and AlphaMissense, as well as VEP's predicted effects on genes and your own annotation files.
- **The built-in IGV viewer** shows your BAMs, cFASTAs, VCFs and microarray files side by side. Keep in mind that VCF and microarray files only have entries at some positions.

## Speed and platforms

We went "hog wild", as they say, with VR* coding: adding new tools, alternate methods, and support for new sequencers like Ultima Genomics. We also tuned many of the common bioinformatic tools and compiled them for Windows, Linux and macOS, on both x86_64 and Arm (including Apple M*) processors. The tools adjust to your machine and can use an Nvidia graphics card or Apple M* processor for some tasks.

We tried to make all platforms the same, but had to break this rule to enable some exciting new features. Linux has the most complete set of tools. A few are still not on Windows, and we are working on those. For example, Ensembl VEP runs only on Linux and macOS, while the new default vep-rs engine also runs on Windows after our port. Mac and Randy test on their own machines, and GitHub's servers run further checks.

Teemu took on rewriting the GATK tools we use from Java into Rust, using AI of course. [rgatk](https://github.com/teepean/rgatk) is built for six platforms. In [its published comparisons](https://github.com/teepean/rgatk#accuracy-and-performance), whole-genome variant records were identical to GATK 4.6.2.0, and most tasks ran about 6 to 24 times faster. You can install it as an option here. We label it Experimental while we finish our own checks. If you use HaplotypeCaller, GenotypeGVCFs or Ultima duplicate marking today, check it out.

## Installing, downloads and privacy

There are now dedicated installers for each platform, instead of a common .zip and a script to figure out. The App installer also installs the CLI if you do not have it, and there are full uninstallers. Programs go in the standard locations. The large data folders default to your home folder, so you can more easily find them and move them to a network drive or fast SSD.

As before, we try to hide the complexity, adjusting the pipeline or offering to download additional datasets when they are needed. The tool only downloads with your approval, and it only scans the folders you choose. See [Privacy](privacy.html) for the details.

Some tools and datasets are licensed only for non-commercial use. If you tell us that your use is commercial, those are turned off. We cannot distribute a few useful ones because of their licences, but can use them if you install them yourself and tell us where they are.

## Who did this

*VR is Vibe Coding with Rigour. We put as much effort into verification as into new functionality, checking against known, published standards as well as our own previous work. We are programmers who happened to be turned into program managers, with a team of experts at our disposal to direct and manage.

A final acknowledgement. Over the years, many have gone in to refactor the old code. It grew from the initial 1,500 lines of v1 to over 25,000 in the last release before this rewrite. Like mushrooms, we never knew where the growth would come, but tried to architect, manage and re-architect it along the way. Most of the rewrite attempts failed because they did not understand the intricacies of a code base covering so many edge cases and nuances.

Only when Mac came along and worked hard to honor that embedded knowledge did we start to see something useful come about. And when he could add features in hours to days that we had been working toward for years, the writing was on the wall about which code base to work from. Mac had a small bioinformatics startup before joining the AI industry full time, and works on this code base to satisfy his still simmering needs in this space. We continue to be ecstatic to join forces with him.
:::
:::
