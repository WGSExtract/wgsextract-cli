#pragma once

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
