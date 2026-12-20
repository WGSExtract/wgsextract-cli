"""Import-only former bcftools calling definitions for pickle compatibility."""

from wgsextract_cli.commands.call.contig_calling import _DENSE_DEPTH as _DENSE_DEPTH
from wgsextract_cli.commands.call.contig_calling import _DRAW_DEPTH as _DRAW_DEPTH
from wgsextract_cli.commands.call.contig_calling import _LEAD_IN as _LEAD_IN
from wgsextract_cli.commands.call.contig_calling import Window as Window
from wgsextract_cli.commands.call.contig_calling import _bam_contigs as _bam_contigs
from wgsextract_cli.commands.call.contig_calling import _ContigCaller as _ContigCaller
from wgsextract_cli.commands.call.contig_calling import _cram_contigs as _cram_contigs
from wgsextract_cli.commands.call.contig_calling import _dense_listing as _dense_listing
from wgsextract_cli.commands.call.contig_calling import (
    _parallel_contigs as _parallel_contigs,
)
from wgsextract_cli.commands.call.contig_calling import _pipeline as _pipeline
from wgsextract_cli.commands.call.contig_calling import _pos as _pos
from wgsextract_cli.commands.call.contig_calling import _pump as _pump
from wgsextract_cli.commands.call.contig_calling import (
    _read_stretches as _read_stretches,
)
from wgsextract_cli.commands.call.contig_calling import _single_sample as _single_sample
from wgsextract_cli.commands.call.contig_calling import _Splice as _Splice
from wgsextract_cli.commands.call.contig_calling import _split_batches as _split_batches
from wgsextract_cli.commands.call.contig_calling import (
    _split_by_contig as _split_by_contig,
)
from wgsextract_cli.commands.call.contig_calling import (
    _split_drawing_batches as _split_drawing_batches,
)
from wgsextract_cli.commands.call.contig_calling import _Stretch as _Stretch
from wgsextract_cli.commands.call.contig_calling import _tee as _tee
from wgsextract_cli.commands.call.contig_calling import _then_report as _then_report
from wgsextract_cli.commands.call.contig_calling import (
    call_small_variants as call_small_variants,
)
from wgsextract_cli.commands.call.contig_calling import (
    calling_contigs as calling_contigs,
)
from wgsextract_cli.commands.call.contig_calling import calling_jobs as calling_jobs
from wgsextract_cli.commands.call.contig_calling import (
    mpileup_region_args as mpileup_region_args,
)
from wgsextract_cli.commands.call.contig_calling import (
    populated_contigs as populated_contigs,
)
