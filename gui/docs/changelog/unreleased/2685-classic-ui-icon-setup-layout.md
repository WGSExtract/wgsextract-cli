## Fixed

- Served the Classic UI sidebar logo and browser favicon from the app's assets directory with strict path confinement and no symlink traversal, fixing the broken icon placeholder and 404 favicon responses.
- Recognized an already configured or installed WGS Extract Python environment when reporting Classic setup status and loading data tables, preventing false-positive Run Setup locks on My Genomes, Reference Data, Reference Genomes, and Tools.
- Prevented stacking two Run Setup banners when setup is genuinely incomplete by showing a single prompt per page.
- Consolidated repeated `Missing: BAM/CRAM` action captions into a single line while keeping disabled button tooltips and accessible descriptions intact.
- Added spacing before info icons inside checkbox labels, separated side-by-side inline option groups, and constrained table containers inside grid cards to eliminate horizontal overflow on the Classic Tools page.
