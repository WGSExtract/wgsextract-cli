"""Shared interpretation limits for SMN copy-number evidence."""

NOT_DIAGNOSIS = (
    "SMN copy number from sequencing is a screening estimate, not a diagnosis; "
    "confirm with a clinical test (MLPA or qPCR) and genetic counselling."
)
# SMNCopyNumberCaller's GMMs and depth normalization are calibrated on, and
# documented for, WGS of at least 30x (#619): below it no calls are reported.
MIN_DEPTH = 30.0
# SMNCopyNumberCaller warns about uneven coverage above this MAD.
MAX_COVERAGE_MAD = 0.11
