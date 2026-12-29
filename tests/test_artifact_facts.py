"""File facts must follow the current artifact and its index."""

import os
from pathlib import Path

from wgsextract_cli.core.artifact_facts import file_facts


def test_3157_file_facts_refreshes_after_same_size_atomic_replacement(tmp_path: Path):
    path = tmp_path / "sample.vcf"
    header = (
        "##fileformat=VCFv4.2\n"
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\t{}\n"
    )
    path.write_text(header.format("FIRST"), encoding="utf-8")
    original = path.stat()
    assert file_facts(str(path), "vcf").samples == ["FIRST"]
    replacement = tmp_path / "replacement.vcf"
    replacement.write_text(header.format("OTHER"), encoding="utf-8")
    os.utime(replacement, ns=(original.st_atime_ns, original.st_mtime_ns))
    replacement.replace(path)
    assert path.stat().st_size == original.st_size
    assert path.stat().st_mtime_ns == original.st_mtime_ns
    assert file_facts(str(path), "vcf").samples == ["OTHER"]


def test_3157_file_facts_refreshes_after_same_size_index_replacement(tmp_path: Path):
    import gzip
    import struct

    path = tmp_path / "sample.bam"
    header = b"@HD\tVN:1.6\n@SQ\tSN:chr1\tLN:20\n"
    path.write_bytes(
        gzip.compress(b"BAM\x01" + struct.pack("<i", len(header)) + header)
    )
    index = tmp_path / "sample.bam.bai"
    index.write_bytes(b"BAI\x01" + struct.pack("<iii", 1, 0, 0))
    original = index.stat()
    assert file_facts(str(path), "bam").index.state == "ready"
    replacement = tmp_path / "replacement.bai"
    replacement.write_bytes(b"XXXX" + index.read_bytes()[4:])
    os.utime(replacement, ns=(original.st_atime_ns, original.st_mtime_ns))
    replacement.replace(index)
    assert file_facts(str(path), "bam").index.state == "mismatched"


def test_3157_file_facts_uses_bam_binary_dictionary_without_text_sq(tmp_path: Path):
    import gzip
    import struct

    path = tmp_path / "binary.bam"
    header = b"@HD\tVN:1.6\n"
    dictionary = struct.pack("<ii", 1, 5) + b"chr1\0" + struct.pack("<i", 20)
    path.write_bytes(
        gzip.compress(b"BAM\x01" + struct.pack("<i", len(header)) + header + dictionary)
    )
    index = tmp_path / "binary.bam.bai"
    index.write_bytes(b"BAI\x01" + struct.pack("<iii", 1, 0, 0))
    facts = file_facts(str(path), "bam")
    assert facts.lengths == {"chr1": 20}
    assert facts.index.state == "ready"
