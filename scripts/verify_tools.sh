#!/bin/bash
# Verify that all required bioinformatics tools are installed and functional

set -e

echo "Verifying mandatory tool installations..."

tools=(
    "samtools"
    "bcftools"
    "tabix"
    "bwa"
    "minimap2"
    "fastp"
    "fastqc"
)

# Optional but supported tools
optional_tools=(
    "vep"
    "gatk"
    "run_deepvariant"
    "dv_call_variants.py"
    "delly"
    "freebayes"
)

for tool in "${tools[@]}"; do
    if command -v "$tool" >/dev/null 2>&1; then
        echo "✅ $tool is installed."
        status=0
        if [[ "$tool" == "bwa" ]]; then
            # bwa prints usage and exits 1 when invoked without a subcommand.
            output=$("$tool" 2>&1) || status=$?
            accepted=1
            lines=3
        else
            output=$("$tool" --version 2>&1) || status=$?
            accepted=0
            lines=1
        fi
        printf '%s\n' "$output" | sed -n "1,${lines}p"
        if [[ "$status" -ne "$accepted" ]]; then
            echo "❌ $tool probe failed (exit $status)."
            exit 1
        fi
    else
        echo "❌ $tool is NOT installed."
        exit 1
    fi
done

echo "Verifying optional tools..."
for tool in "${optional_tools[@]}"; do
    if command -v "$tool" >/dev/null 2>&1; then
        echo "✅ $tool is installed."
        # Use a subshell to avoid exit on help/version failure
        ("$tool" --help 2>&1 | head -n 1) || echo "($tool available)"
    else
        echo "⚠️ $tool is NOT installed (optional)."
    fi
done

echo "All mandatory tools verified successfully."
