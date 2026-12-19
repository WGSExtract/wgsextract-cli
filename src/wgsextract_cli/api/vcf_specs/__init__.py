"""Internal VCF parameter specifications.

Shared field factories and file-format declarations back the public
``api.vcf`` facade and task-owned specs in ``api._specs``. Public entrypoints
stay in their facades; facade aliases retain old pickle lookups while types
remain source-discoverable.
"""
