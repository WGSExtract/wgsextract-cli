## Fixed

- Deleting generated outputs in the Library stays blocked while the My
  Genomes folder can't be opened, and a lab mark in a catalog deep inside an
  older genome folder now protects its file. A folder scan keeps the lab
  marks you set in the Library. Unlisting a file that another person's
  catalog calls generated keeps it protected and restorable if saving the
  Library fails partway, and a lab/generated change across several catalogs
  now names the files it did and didn't change when one save fails
  ([#2275](https://github.com/WGSExtract/wgsextract-cli/issues/2275)).
