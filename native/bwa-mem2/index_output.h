#pragma once

#include <cerrno>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <fstream>
#include <string>

// Keep the upstream index bytes, but never report success after an I/O failure.
class WgseIndexOutput {
    std::string path_;
    std::ofstream stream_;

    void check() const {
        if (!stream_) {
            const int error = errno ? errno : EIO;
            std::fprintf(stderr, "ERROR! Unable to write index file: %s: %s\n",
                         path_.c_str(), std::strerror(error));
            std::exit(EXIT_FAILURE);
        }
    }

public:
    explicit WgseIndexOutput(const std::string& path) : path_(path) {
        errno = 0;
        stream_.open(path_, std::ios::out | std::ios::binary);
        check();
    }

    void write(const char* data, std::streamsize size) {
        errno = 0;
        stream_.write(data, size);
        check();
    }

    void close() {
        errno = 0;
        stream_.close(); // Includes flushing buffered bytes; close can fail too.
        check();
    }
};
