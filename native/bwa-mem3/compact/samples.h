#pragma once

#include "checkpoint.h"

namespace compact {

// The disk index samples every eighth row. Retain every sixteenth row in
// memory; the last chunk can contain an odd number of samples.
inline void keep_even(const uint32_t *src, uint32_t *dest, size_t count) {
    for (size_t j = 0; j < count; j += 2) *dest++ = src[j];
}

inline bool pack_high_bits(const uint8_t *src, int8_t *dest, size_t count) {
    for (size_t j = 0; j < count; j += 16) {
        uint8_t bits = 0;
        for (size_t k = 0; k < 8 && j + 2 * k < count; ++k) {
            const auto high = src[j + 2 * k];
            if (high > 1) return false;
            bits |= high << k;
        }
        *dest++ = static_cast<int8_t>(bits);
    }
    return true;
}

inline int64_t high_bit(const int8_t *bits, int64_t sample) {
    return (static_cast<uint8_t>(bits[sample / 8]) >> (sample & 7)) & 1;
}

} // namespace compact
