#include "samples.h"

#include <cassert>
#include <vector>

int main() {
    for (int n : {1, 2, 15, 16, 17, 16383, 16384, 16385, 16400, 1048577}) {
        std::vector<uint32_t> input(n);
        std::vector<uint8_t> high(n + 1);
        for (int i = 0; i < n; ++i) {
            input[i] = UINT32_MAX - i;
            high[i + 1] = (i % 5 != 0);
        }
        std::vector<uint32_t> output((n + 1) / 2);
        std::vector<int8_t> packed((n + 15) / 16);
        assert(compact::pack_high_bits(high.data() + 1, packed.data(), n));
        compact::keep_even(input.data(), output.data(), n);
        for (int i = 0; i < n; i += 2) {
            const auto value = (compact::high_bit(packed.data(), i / 2) << 32) | output[i / 2];
            assert(value == (int64_t(high[i + 1]) << 32) + input[i]);
        }
        high[1 + (n - 1) / 2 * 2] = 2;
        assert(!compact::pack_high_bits(high.data() + 1, packed.data(), n));
    }
}
