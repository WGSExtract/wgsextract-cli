// #3166: run this same fixture against the pre-fix and patched inference library.
// A successful prediction is not sufficient: the process must also exit cleanly.
#include "deepvariant/native/onnx_inference.h"

#include <cmath>
#include <cstdio>
#include <memory>
#include <string>
#include <vector>

int main(int argc, char** argv) {
  if (argc != 3) {
    std::fprintf(stderr, "usage: onnx_environment_lifetime weights.dvw cpu|cuda|auto\n");
    return 2;
  }
  using Model = deepvariant::OnnxInception;
  const std::string backend = argv[2];
  if (backend != "cpu" && backend != "cuda" && backend != "auto") return 2;
  const auto device = backend == "cpu" ? Model::Device::kCpu
                    : backend == "cuda" ? Model::Device::kCuda
                                        : Model::Device::kAuto;
  std::vector<uint8_t> image(100 * 221 * 7, 128);
  std::vector<float> reference;
  auto create = [&]() {
    return Model::Create(argv[1], 100, 221, 7, device, 1, 0);
  };
  auto predict = [&](Model& model) {
    float probabilities[3];
    if (backend == "cuda" && !model.UsesCuda()) return false;
    if (backend == "cpu" && model.UsesCuda()) return false;
    if (!model.Predict(image.data(), 1, probabilities)) return false;
    float total = 0;
    for (int i = 0; i < 3; ++i) {
      if (!std::isfinite(probabilities[i]) || probabilities[i] < 0 ||
          probabilities[i] > 1) return false;
      if (!reference.empty() && std::fabs(reference[i] - probabilities[i]) > 1e-6f)
        return false;
      total += probabilities[i];
    }
    if (std::fabs(total - 1) > 1e-5f) return false;
    if (reference.empty()) reference.assign(probabilities, probabilities + 3);
    return true;
  };
  for (int iteration = 0; iteration < 2; ++iteration) {
    auto first = create();
    auto second = create();
    if (!first || !second || !predict(*first)) return 1;
    first.reset();
    // Releasing one Env must not invalidate a concurrent model's session.
    if (!predict(*second)) return 1;
    second.reset();
    // The next iteration reconstructs the last released Env and providers.
  }
  std::fprintf(stderr, "Predictions and scoped destruction complete; returning normally\n");
  return 0;
}
