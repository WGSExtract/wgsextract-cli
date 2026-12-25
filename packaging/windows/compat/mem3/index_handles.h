#pragma once

// Reopen the original file, not a possibly replaced path. The UCRT does not
// supply distinct inode numbers for upstream's path-based identity check.
static inline int wgse_worker_fd(int shared_fd)
{
    HANDLE file = ReOpenFile((HANDLE)_get_osfhandle(shared_fd), GENERIC_READ,
                             FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
                             FILE_FLAG_SEQUENTIAL_SCAN);
    if (file == INVALID_HANDLE_VALUE) return shared_fd;
    int fd = _open_osfhandle((intptr_t)file, _O_BINARY | _O_RDONLY | _O_NOINHERIT);
    if (fd >= 0) return fd;
    CloseHandle(file);
    return shared_fd;
}

// re-sa publishes its replacement while the original index is still mapped.
// UCRT open() does not share delete access, which prevents ReplaceFile.
static inline int wgse_open_resample(const char *path)
{
    HANDLE file = CreateFileA(path, GENERIC_READ, FILE_SHARE_READ | FILE_SHARE_DELETE,
                              NULL, OPEN_EXISTING, FILE_ATTRIBUTE_NORMAL, NULL);
    if (file == INVALID_HANDLE_VALUE) {
        errno = GetLastError() == ERROR_FILE_NOT_FOUND ? ENOENT : EACCES;
        return -1;
    }
    int fd = _open_osfhandle((intptr_t)file, _O_BINARY | _O_RDONLY | _O_NOINHERIT);
    if (fd < 0) CloseHandle(file);
    return fd;
}
