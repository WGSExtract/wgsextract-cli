#pragma once

#include "checkpoint.h"

namespace compact {

// The disk index samples every eighth row. Retain every sixteenth row in
// memory; the last chunk can contain an odd number of samples.
template <typename T>
inline void load_even(FILE *in, T *dest, int64_t count) {
    T block[16384];
    for (int64_t off = 0; off < count; off += 16384) {
        const size_t n = count - off < 16384 ? count - off : 16384;
        if (std::fread(block, sizeof(T), n, in) != n) reject("truncated suffix array");
        for (size_t j = 0; j < n; j += 2) *dest++ = block[j];
    }
}

} // namespace compact
