"""Former-definition pickle lookups for reference genomes and datasets."""

from wgsextract_cli.commands.data_resources.datasets import _DataOp as _DataOp
from wgsextract_cli.commands.data_resources.datasets import _delete as _delete
from wgsextract_cli.commands.data_resources.datasets import (
    _delete_gene_maps as _delete_gene_maps,
)
from wgsextract_cli.commands.data_resources.datasets import (
    _delete_resource as _delete_resource,
)
from wgsextract_cli.commands.data_resources.datasets import (
    _download_gene_maps as _download_gene_maps,
)
from wgsextract_cli.commands.data_resources.datasets import (
    _record_ybrowse_snapshot as _record_ybrowse_snapshot,
)
from wgsextract_cli.commands.data_resources.datasets import (
    _run_downloader as _run_downloader,
)
from wgsextract_cli.commands.data_resources.datasets import check_gnomad as check_gnomad
from wgsextract_cli.commands.data_resources.datasets import (
    remove_library_dataset as remove_library_dataset,
)
from wgsextract_cli.commands.data_resources.datasets import run_aadr as run_aadr
from wgsextract_cli.commands.data_resources.datasets import (
    run_alphamissense as run_alphamissense,
)
from wgsextract_cli.commands.data_resources.datasets import (
    run_ancestry_reference as run_ancestry_reference,
)
from wgsextract_cli.commands.data_resources.datasets import (
    run_bootstrap as run_bootstrap,
)
from wgsextract_cli.commands.data_resources.datasets import run_cadd as run_cadd
from wgsextract_cli.commands.data_resources.datasets import run_clinvar as run_clinvar
from wgsextract_cli.commands.data_resources.datasets import run_dbsnp as run_dbsnp
from wgsextract_cli.commands.data_resources.datasets import run_gene_map as run_gene_map
from wgsextract_cli.commands.data_resources.datasets import run_gerp as run_gerp
from wgsextract_cli.commands.data_resources.datasets import run_gnomad as run_gnomad
from wgsextract_cli.commands.data_resources.datasets import (
    run_gnomad_sv as run_gnomad_sv,
)
from wgsextract_cli.commands.data_resources.datasets import (
    run_haplogrep_reference as run_haplogrep_reference,
)
from wgsextract_cli.commands.data_resources.datasets import (
    run_imputation as run_imputation,
)
from wgsextract_cli.commands.data_resources.datasets import (
    run_microarray_targets as run_microarray_targets,
)
from wgsextract_cli.commands.data_resources.datasets import run_pharmgkb as run_pharmgkb
from wgsextract_cli.commands.data_resources.datasets import run_phylop as run_phylop
from wgsextract_cli.commands.data_resources.datasets import run_revel as run_revel
from wgsextract_cli.commands.data_resources.datasets import run_somalier as run_somalier
from wgsextract_cli.commands.data_resources.datasets import run_spliceai as run_spliceai
from wgsextract_cli.commands.data_resources.datasets import run_ybrowse as run_ybrowse
from wgsextract_cli.commands.data_resources.datasets import (
    run_yleaf_reference as run_yleaf_reference,
)

from .genomes import _catalog_genome as _catalog_genome
from .genomes import _delete_genome as _delete_genome
from .genomes import _install_from_mirrors as _install_from_mirrors

# Former-definition lookups for pickles; active genome consumers use genomes.
from .genomes import _library as _library
from .genomes import _record_genome as _record_genome
from .genomes import cmd_get as cmd_get
from .genomes import cmd_remove as cmd_remove
from .genomes import run_get as run_get
from .genomes import run_remove as run_remove
