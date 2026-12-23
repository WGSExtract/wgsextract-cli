#include "checkpoint.h"

#include <cassert>

int main() {
    for (int length = 1; length <= 64; ++length) {
        for (int sentinel = 0; sentinel < length; ++sentinel) {
            CP_OCC disk = {};
            disk.cp_count[2] = UINT32_MAX;
            for (int i = 0; i < length; ++i)
                if (i != sentinel) disk.one_hot_bwt_str[i % 4] |= UINT64_C(1) << (63 - i);

            alignas(8) unsigned char buffer[1 + sizeof disk];
            std::memcpy(buffer + 1, &disk, sizeof disk);
            compact::Checkpoint packed;
            const auto mask = compact::valid_bits(64, 64 + length, 64 + sentinel);
            assert(packed.encode(buffer + 1, mask));
            const auto copy = packed.expand(64 + length - 1, 64 + sentinel, 64 + length);
            assert(std::memcmp(&disk, &copy, sizeof disk) == 0);

            disk.one_hot_bwt_str[0] |= UINT64_C(1) << (63 - sentinel);
            assert(!packed.encode(&disk, mask));
        }
    }
    CP_OCC bad = {};
    compact::Checkpoint packed;
    bad.cp_count[0] = INT64_C(1) << 32;
    assert(!packed.encode(&bad, 0));
    bad.cp_count[0] = 0;
    bad.one_hot_bwt_str[0] = bad.one_hot_bwt_str[1] = 1;
    assert(!packed.encode(&bad, 1));
}
