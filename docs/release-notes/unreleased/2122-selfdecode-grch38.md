## Changed

- `microarray --formats selfdecode` now writes SelfDecode's file on GRCh38
  only, as SelfDecode delivers it, whatever the input's build. Its marker
  list comes from a current GRCh38 SelfDecode export (686,779 markers, up
  from 686,763), and its header names the kit's marker count, sex and date as
  SelfDecode's does. The earlier SelfDecode output used GRCh37 positions;
  older SelfDecode files of that kind are still recognised on import.
- The packaged CHM13 site map is rebuilt for SelfDecode's GRCh38 markers, so
  `microarray` on CHM13 input calls them too (2,991,108 sites).
