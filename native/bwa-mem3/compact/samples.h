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

inline void load_high_bits(FILE *in, int8_t *dest, int64_t count) {
    uint8_t block[16384];
    for (int64_t off = 0; off < count; off += 16384) {
        const size_t n = count - off < 16384 ? count - off : 16384;
        if (std::fread(block, 1, n, in) != n) reject("truncated suffix high bytes");
        for (size_t j = 0; j < n; j += 16) {
            uint8_t bits = 0;
            for (size_t k = 0; k < 8 && j + 2 * k < n; ++k) {
                const auto high = block[j + 2 * k];
                if (high > 1) reject("suffix position exceeds 33 bits");
                bits |= high << k;
            }
            *dest++ = static_cast<int8_t>(bits);
        }
    }
}

inline int64_t high_bit(const int8_t *bits, int64_t sample) {
    return (static_cast<uint8_t>(bits[sample / 8]) >> (sample & 7)) & 1;
}

} // namespace compact
