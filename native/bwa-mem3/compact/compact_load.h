#pragma once

#include <thread>

// Included in FMI_search.cpp after its checked pread and private-fd helpers.
namespace compact {

template <typename T, typename Convert>
void read_blocks(FILE *in, const char *path, size_t count, int threads, Convert convert) {
    const off_t start = ftello(in);
    if (start < 0) reject("cannot locate index section");
    const int shared = fileno(in);
    const int workers = fmi_pread_worker_count(count * sizeof(T), threads);
    constexpr size_t capacity = (1u << 20) / sizeof(T);
    // Each output byte represents 16 input high bytes. Partition whole
    // blocks so adjacent workers never write the same partial output byte.
    static_assert(capacity % 16 == 0, "unaligned suffix block");
    const size_t blocks = (count + capacity - 1) / capacity;
    auto read_lane = [&](int lane) {
        const int fd = lane ? open_worker_fd(path, shared) : shared;
        std::vector<T> scratch(std::min(count, capacity));
        const size_t first = (blocks * lane / workers) * capacity;
        const size_t end = std::min(count, (blocks * (lane + 1) / workers) * capacity);
        for (size_t i = first; i < end; i += capacity) {
            const size_t n = std::min(end - i, capacity);
            PreadChunk chunk{fd, reinterpret_cast<char *>(scratch.data()), n * sizeof(T),
                             start + static_cast<off_t>(i * sizeof(T))};
            pread_chunk_worker(&chunk);
            convert(scratch.data(), i, n);
        }
        if (fd != shared) close(fd);
    };
    // The packaged CPU builds do not link an OpenMP runtime.
    std::vector<std::thread> readers;
    readers.reserve(workers - 1);
    for (int lane = 1; lane < workers; ++lane) {
        try {
            readers.emplace_back(read_lane, lane);
        } catch (const std::system_error &) {
            read_lane(lane);
        }
    }
    read_lane(0);
    for (auto &reader : readers) reader.join();
    if (fseeko(in, start + static_cast<off_t>(count * sizeof(T)), SEEK_SET) != 0)
        reject("cannot advance index stream");
}

inline void load_checkpoints(FILE *in, Checkpoint *dest, int64_t rows, int64_t sentinel_row,
                             const char *path, int threads) {
    read_blocks<CP_OCC>(in, path, rows / 64 + 1, threads,
        [=](const CP_OCC *src, size_t off, size_t n) {
            for (size_t j = 0; j < n; ++j) {
                const auto i = off + j;
                if (!dest[i].encode(src + j, valid_bits(64 * i, rows, sentinel_row)))
                    pread_chunk_fail("Invalid checkpoint or occurrence count exceeds 32 bits\n");
            }
        });
}

inline void load_high_bits(FILE *in, int8_t *dest, size_t count, const char *path, int threads) {
    read_blocks<uint8_t>(in, path, count, threads,
        [=](const uint8_t *src, size_t off, size_t n) {
            if (!pack_high_bits(src, dest + off / 16, n))
                pread_chunk_fail("Suffix position exceeds 33 bits\n");
        });
}

inline void load_even(FILE *in, uint32_t *dest, size_t count, const char *path, int threads) {
    read_blocks<uint32_t>(in, path, count, threads,
        [=](const uint32_t *src, size_t off, size_t n) {
            keep_even(src, dest + off / 2, n);
        });
}

} // namespace compact
