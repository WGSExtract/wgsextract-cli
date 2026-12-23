#pragma once

#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <unistd.h>

#include "fmi_seed_api.h"

namespace compact {

[[noreturn]] inline void reject(const char *reason) {
    std::fprintf(stderr, "bwa-mem3-compact: %s; use stock bwa-mem3\n", reason);
    std::exit(EXIT_FAILURE);
}

// Only the two stock stride-8 layouts: BWA-MEM2 ends at the sentinel;
// bwa-mem3 appends the sample shift. Never guess a shift from a bad trailer.
inline int64_t sentinel(int fd, int64_t bytes, int64_t rows) {
    const int64_t offset = 48 + 64 * (rows / 64 + 1) + 5 * (rows / 8 + 1);
    int64_t tail[2] = {};
    const auto size = bytes - offset;
    if ((size != 8 && size != 16) || pread(fd, tail, size, offset) != size ||
        (size == 16 && tail[1] != 3) || tail[0] < 0 || tail[0] >= rows)
        reject("invalid or unsupported .bwt.2bit.64 index (expected stride 8)");
    return tail[0];
}

inline uint64_t valid_bits(int64_t start, int64_t rows, int64_t sentinel_row) {
    const auto left = rows - start;
    uint64_t mask = left >= 64 ? UINT64_MAX : left > 0 ? UINT64_MAX << (64 - left) : 0;
    if (start == (sentinel_row & ~int64_t(63)))
        mask &= ~(UINT64_C(1) << (63 - (sentinel_row & 63)));
    return mask;
}

struct Checkpoint {
    uint32_t cp_count[4];
    uint64_t lo, hi;

    bool encode(const void *src, uint64_t valid) {
        CP_OCC disk;
        std::memcpy(&disk, src, sizeof disk);
        uint64_t seen = 0;
        for (unsigned b = 0; b < 4; ++b) {
            if (uint64_t(disk.cp_count[b]) > UINT32_MAX || (seen & disk.one_hot_bwt_str[b]))
                return false;
            cp_count[b] = uint32_t(disk.cp_count[b]);
            seen |= disk.one_hot_bwt_str[b];
        }
        lo = disk.one_hot_bwt_str[1] | disk.one_hot_bwt_str[3];
        hi = disk.one_hot_bwt_str[2] | disk.one_hot_bwt_str[3];
        return seen == valid;
    }

    CP_OCC expand(int64_t row, int64_t sentinel_row, int64_t rows) const {
        CP_OCC disk;
        for (unsigned b = 0; b < 4; ++b) disk.cp_count[b] = cp_count[b];
        // A and the sentinel both have code 00. Neither the sentinel nor
        // padding at the tail belongs in the A occurrence count.
        disk.one_hot_bwt_str[0] = ~(lo | hi) & valid_bits(row & ~int64_t(63), rows, sentinel_row);
        disk.one_hot_bwt_str[1] = lo & ~hi;
        disk.one_hot_bwt_str[2] = hi & ~lo;
        disk.one_hot_bwt_str[3] = lo & hi;
        return disk;
    }
};

static_assert(sizeof(CP_OCC) == 64 && sizeof(Checkpoint) == 32, "checkpoint layout changed");

inline void load_checkpoints(FILE *in, Checkpoint *dest, int64_t rows, int64_t sentinel_row) {
    CP_OCC block[1024];
    const int64_t count = rows / 64 + 1;
    for (int64_t off = 0; off < count; off += 1024) {
        const size_t n = count - off < 1024 ? count - off : 1024;
        if (std::fread(block, sizeof(CP_OCC), n, in) != n) reject("truncated checkpoints");
        for (size_t j = 0; j < n; ++j) {
            const int64_t i = off + j;
            if (!dest[i].encode(block + j, valid_bits(64 * i, rows, sentinel_row)))
                reject("invalid checkpoint or occurrence count exceeds 32 bits");
        }
    }
}

} // namespace compact
