#include <cstdlib>

namespace {
struct Scratch {
    void *data = nullptr;
    size_t capacity = 0;
    void (*release)(void *) = nullptr;
    void reset() {
        if (data) (release ? release : std::free)(data);
        data = nullptr;
    }
    ~Scratch() { reset(); }
};
}

// Reuse one buffer per mapping thread, not one per Win32 fiber.
extern "C" void *wgse_windows_sort_scratch(size_t size, void (*release)(void *)) {
    thread_local Scratch scratch;
    if (!scratch.data || size > scratch.capacity || release != scratch.release) {
        void *data = std::calloc(1, size ? size : 1);
        if (!data) return nullptr;
        scratch.reset();
        scratch.data = data;
        scratch.capacity = size;
        scratch.release = release;
    }
    return scratch.data;
}
