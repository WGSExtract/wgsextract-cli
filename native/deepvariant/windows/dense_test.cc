// Exercise the actual MinGW dense loop with unaligned rows and a short tail.
#include "deepvariant/native/small_model_dense.h"

#include <cmath>
#include <cstdio>
#include <cstring>
#include <vector>

#if defined(__x86_64__)
#include <windows.h>
#endif

namespace {
bool Check(int inputs, int outputs) {
  std::vector<float> x(inputs + 1), weights(inputs * outputs + 1);
  std::vector<float> bias(outputs + 1), expected(outputs + 2, -123.0f);
  auto actual = expected;
  for (int i = 0; i < inputs; ++i) {
    x[i + 1] = i == 0 ? -1.0f : i == 1 ? 0x1.000002p0f : (i % 13 - 6) * 0.07f;
    for (int o = 0; o < outputs; ++o) {
      weights[i * outputs + o + 1] =
          i == 0 ? 1.0f : i == 1 ? 0x1.fffffep-1f : ((o + i) % 17 - 8) * 0.03f;
    }
  }
  for (int o = 0; o < outputs; ++o) {
    bias[o + 1] = o * 0.002f;
    float acc = 0.0f;
    for (int i = 0; i < inputs; ++i) {
      acc = std::fma(x[i + 1], weights[i * outputs + o + 1], acc);
    }
    expected[o + 1] = acc + bias[o + 1];
  }
  // (1 + 2^-23) * (1 - 2^-24) - 1 rounds to zero if split.
  if (inputs == 2 && expected[1] != 0x1.fffffcp-25f) return false;
  deepvariant::DenseFp32(x.data() + 1, inputs, weights.data() + 1,
                         bias.data() + 1, outputs, actual.data() + 1);
  return std::memcmp(expected.data(), actual.data(),
                     actual.size() * sizeof(float)) == 0;
}
}  // namespace

int main() {
#if defined(__x86_64__)
  // Only this test process uses the UCRT's non-FMA3 path for the oracle.
  using SetFma = int (*)(int);
  const auto proc = GetProcAddress(GetModuleHandleW(L"ucrtbase.dll"),
                                   "_set_FMA3_enable");
  SetFma set_fma = nullptr;
  static_assert(sizeof(proc) == sizeof(set_fma));
  std::memcpy(&set_fma, &proc, sizeof(proc));
  if (set_fma != nullptr) {
    std::printf("UCRT FMA3 after disable: %d\n", set_fma(0));
  }
#endif
  for (const int in : {2, 70, 750}) {
    for (const int out : {3, 7, 750}) {
      if (!Check(in, out)) {
        std::fprintf(stderr, "FP32 FMA mismatch: %d -> %d\n", in, out);
        return 1;
      }
    }
  }
  std::puts("Windows FP32 fused dense checks passed");
}
