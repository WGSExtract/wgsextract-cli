#include "samples.h"

#include <cassert>
#include <vector>

int main() {
    for (int n : {1, 2, 15, 16, 17, 16383, 16384, 16385, 16400}) {
        std::vector<uint32_t> input(n);
        std::vector<int8_t> high(n);
        for (int i = 0; i < n; ++i) {
            input[i] = UINT32_MAX - i;
            high[i] = (i % 5 != 0);
        }
        std::vector<uint32_t> output((n + 1) / 2);
        FILE *stream = fmemopen(high.data(), high.size(), "rb");
        assert(stream);
        std::vector<int8_t> kept((n + 1) / 2);
        compact::load_even(stream, kept.data(), n);
        std::fclose(stream);
        stream = fmemopen(input.data(), n * sizeof(uint32_t), "rb");
        assert(stream);
        compact::load_even(stream, output.data(), n);
        std::fclose(stream);
        for (int i = 0; i < n; i += 2) {
            assert(kept[i / 2] == high[i]);
            assert(output[i / 2] == input[i]);
        }
    }
}
