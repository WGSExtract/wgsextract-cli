---
output: 'whats-different.html'
title: 'WGSExtract v4/5 to v6 Major Changes'
description: 'The major changes between WGSExtract v4/v5 and the v6 desktop app and CLI.'
eyebrow: 'What''s Different'
heading: 'WGSExtract v4/5 to v6 Major Changes'
lede: 'What changed between the WGSExtract v4 and v5 releases and the new v6 desktop app and CLI.'
actions: 'Download v6|index.html|primary; WGSExtract CLI|https://wgsextract.github.io/wgsextract-cli/'
footer_title: 'What''s Different'
footer_text: 'Major changes from WGSExtract v4/5 to v6.'
---

::: section
::: wrap
## What we did

Key is, we started with the application that we all know and love since 2019. And greatly extended it for the better in many ways.

First, we polished off the CLI interface from the old program.  Something we have been wanting to do for years so the tool could be run on a server driven by scripts. Then we stripped out and rebuilt the GUI; which we had been slowly pulling apart. Finally, we used coding tools to rewrite the tool, check it into GitHub for revision control, and add test cases to verify everything was working.  Outputs were changed to JSON files in addition to writing HTML files for the GUI, for convenience.  This CLI-only backend is still called "wgsextract". The new front-end is the App.

Next, we did experimentation with different front-ends and universal installers.  Settling on using WebUI and Tauri for the GUI and Pixi to replace the various package managers and environments on the different platforms (Macports, Homebrew, Bioconda, etc) for the backend. The GUI is now consistent, modern and full featured. But that was not enough.  We started exploring different styles and focus parameters and developed multiple GUI candidates.  One was eventually picked.  Now a Classic and Modern are available for the time being; switchable between during the run.

As part of this, we overhauled the installer scripts to handle the change.  And split them into a CLI installer and GUI App installer.  The GUI App installer checks if the CLI is already installed. If not, it installs that as well. This provides dedicated installers for each platform as opposed to downloading a common .zip and learning how to start the installer script for your platform. Full uninstallers still exist as well.  Now the the two features are split and the programs installed in standard locations, we moved the default large data folders to the users home. Allowing the user to more easily track and relocate them to network or fast SSD drives; as appropriate.

Then we started going "hog wild" as they say.  Doing VR* coding to greatly expand the features available. Adding lots of new transformations and tools to the platform.  In some cases as alternate methods. In others to support new sequencers like Ultima Genomics. As part of this, the AI agents were trained to figure out how to optimize many of the common bioinformatic tools on the various platforms. Gaining significant performance with no change in behavior. Adding graphical engine accelerators for those with Nvidia graphic cards or Apple M* processors with built in neural engines. As a result, the features available vary a lot by platform now.  A Linux / Unix platform for the CLI is now more "the best" than before. We tried to make all platforms the same but had to break this rule to enable some exciting, new features.  For example, Ensembl VEP runs only on Linux and macOS, while the new default vep-rs engine also runs on Windows after our port.

As all these new tools and options really crowded the GUI, we added a Basic and Advanced mode to the GUI.  In Basic, you are back to the tool you knew and loved. With many automatic, behind the scene features to enable what seem like simple tasks as before. A few new items were actually in v5 that was never really released.  Otherwise, we kept changes to a minimum there.  Changing to Advanced mode exposes all the new features -- new options to refine behavior as well as new features added to the tool.  It is complete with regard to the CLI capabilities.

A big, still unique feature of this tool is checking the validity of the files you received from the testing lab. That continues and expands as the need is found. And the tool continues to automatically adapt to the different nuances of the different labs, sequencing equipment, and back-end processing tools.

The Microarray file generator is the next most used feature that is still mostly unique.  Still so much of the market works off those files and not the expanded WGS results. We did a lot of cleanup there and expanded targets while improving the quality.  More is coming.  But key is files generated should better match actual chip microarray tests coming back from the lab. We actually better match the labs mistakes to more truthfully represent what the lab delivers than what "should be" correct.  A genetic accurate mode is coming to better support accurate documentation of the results. 

We also raised the Microarray files to an equal partner in the tool. Providing analysis, characterization, and more manipulation.  Of both existing files from labs and generated ones here. In that spirit, we took our spec written some five years ago and finally implemented it -- a diploid, consensus multi-FASTA.  Think of it like a compact Microarray file for 30x WGS results -- where all the processing has been done and you are left with the final, easily determined results.  Still mapped to a reference genome for best use.  But a lot easier to use as an interchange format to other outside tools.  We hope the market recognizes this and adopts it as well.

Because almost all sites accepting microarray files for genetic genealogy have closed up, we have started supporting more genetic genealogy features natively. Including a new Ancestral Roots (admixture) tool and others. 

Probably the biggest operational change is we removed the blocking in the GUI.  Preventing the need to start multiple copies of the software to do multiple things in parallel. You can now execute commands in parallel directly.  Each firing off the CLI back-end separately and in parallel. We also removed the need to have the separate, continuous scroll command window showing the scripts of what is executing. Instead, each action in the GUI creates its own scroll window capture. These are hidden by default but easily brought back into view.  When there is a problem, the Settings pane now has an ability to easily report a problem. It can capture the command screen and generate a GitHub issue directly. There are now AI agents watching and continuously working on the Github Issues page in the background.

Coming from v4? The [migration guide](https://github.com/WGSExtract/wgsextract-cli/blob/main/docs/migrating-from-v4.md) maps each v4 button to its new page and command, and lists the changed defaults and the few v4 features that are not yet equivalent.

*VR is Vibe Coding with Rigour. Meaning, we have as much work and effort going into verification as we do in new functionality.  We are not just slapping tools together. We are verifying against known, published standards as well as against our own previous work. We are programmers who happened to be turned into program managers with a team of experts at our disposal to direct and manage.

A final acknowledgement.  Many have, over the years, gone in to refactor the old code.  It grew from the initial 1,500 lines of v1 to over 25,000 in the last release before this rewrite.  Like mushrooms, we never knew where the growth would come; but tried to architect, manage, and re-architect it along the way.  Most of the rewrite attempts failed as they did not understand the intricacies of the code base covering so many edge cases and nuance differences.  Only when Mac came along and worked hard to honor that embedded knowledge did we start to see something useful come about.  And then when he could add features we had been working toward for years in just hours to days, the writing was on the wall of which code base to work from.  Mac had a small bioinformatic startup before joining the AI industry full time and working on this code base to satisfy his still simmering needs in this space. We continue to be ecstatic to join forces with him.
:::
:::
