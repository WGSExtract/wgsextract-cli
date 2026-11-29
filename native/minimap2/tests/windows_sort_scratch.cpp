#include <cstdlib>
#include <thread>

extern "C" void *wgse_windows_sort_scratch(size_t size, void (*release)(void *));

namespace {
int released = 0;

void release(void *data) {
    ++released;
    std::free(data);
}
} // namespace

int main() {
    bool ok = false;
    std::thread worker([&] {
        auto *small = static_cast<unsigned char *>(wgse_windows_sort_scratch(8, release));
        if (!small) return;
        if (wgse_windows_sort_scratch(4, release) != small) return;
        auto *large = static_cast<unsigned char *>(wgse_windows_sort_scratch(32, release));
        if (!large || released != 1 || large[31] != 0) return;
        if (!wgse_windows_sort_scratch(32, nullptr) || released != 2) return;
        ok = true;
    });
    worker.join();
    return ok ? 0 : 1;
}
