#pragma once

#include <direct.h>
#include <time.h>
#ifdef _MSC_VER
#include "wgse_msvc_types.h"
#include "msvc_files.h"
#include <pthread.h>
#define fseeko _fseeki64
#define ftello _ftelli64
#define stat _stat64
#define fstat _fstat64
#define S_ISREG(mode) (((mode) & _S_IFMT) == _S_IFREG)
#define S_ISDIR(mode) (((mode) & _S_IFMT) == _S_IFDIR)
#define F_OK 0
#define R_OK 4
#undef small
#ifndef CLOCK_MONOTONIC
#define CLOCK_MONOTONIC 1
#define CLOCK_THREAD_CPUTIME_ID 3
#ifndef CLOCK_REALTIME
#define CLOCK_REALTIME 0
#endif
static inline int clock_gettime(int id, struct timespec *value)
{
    if (id == CLOCK_REALTIME) return timespec_get(value, TIME_UTC) == TIME_UTC ? 0 : -1;
    if (id == CLOCK_THREAD_CPUTIME_ID) {
        FILETIME created, exited, kernel, user;
        if (!GetThreadTimes(GetCurrentThread(), &created, &exited, &kernel, &user)) return -1;
        uint64_t ticks = ((uint64_t)kernel.dwHighDateTime << 32 | kernel.dwLowDateTime)
                       + ((uint64_t)user.dwHighDateTime << 32 | user.dwLowDateTime);
        value->tv_sec = ticks / 10000000;
        value->tv_nsec = (long)(ticks % 10000000) * 100;
        return 0;
    }
    LARGE_INTEGER count, frequency;
    if (id != CLOCK_MONOTONIC || !QueryPerformanceFrequency(&frequency) ||
        !QueryPerformanceCounter(&count)) return -1;
    value->tv_sec = count.QuadPart / frequency.QuadPart;
    value->tv_nsec = (long)(count.QuadPart % frequency.QuadPart * 1000000000 / frequency.QuadPart);
    return 0;
}
#endif
#endif
#include "wgse_compat.h"
#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <stdint.h>
#include <stdlib.h>
#include <time.h>
#include <windows.h>

#undef PATH_MAX
#define PATH_MAX 32768
#define O_CLOEXEC _O_NOINHERIT

#ifdef _MSC_VER
static inline int nanosleep(const struct timespec *delay, struct timespec *remaining)
{
    Sleep((DWORD)(delay->tv_sec * 1000 + (delay->tv_nsec + 999999) / 1000000));
    if (remaining) { remaining->tv_sec = 0; remaining->tv_nsec = 0; }
    return 0;
}

static inline int ftruncate(int fd, off_t length)
{
    errno_t rc = _chsize_s(fd, length);
    if (rc) { errno = rc; return -1; }
    return 0;
}
#endif

static inline char *wgse_mkdtemp(char *path)
{
    size_t length = strlen(path);
    if (length < 6 || strcmp(path + length - 6, "XXXXXX")) {
        errno = EINVAL;
        return NULL;
    }
    for (int attempt = 0; attempt < 128; ++attempt) {
        unsigned int random;
        if (rand_s(&random) != 0) { errno = EIO; return NULL; }
        snprintf(path + length - 6, 7, "%06x", random & 0xffffff);
        if (!_mkdir(path)) return path;
        if (errno != EEXIST) return NULL;
    }
    return NULL;
}

static inline int setenv(const char *name, const char *value, int overwrite)
{
    if (!overwrite && getenv(name)) return 0;
    return _putenv_s(name, value) ? -1 : 0;
}

#define _SC_PHYS_PAGES 1
#define _SC_PAGE_SIZE 2
#define _SC_PAGESIZE _SC_PAGE_SIZE
#define _SC_NPROCESSORS_ONLN 3
static inline long sysconf(int query)
{
    SYSTEM_INFO system;
    GetSystemInfo(&system);
    if (query == _SC_PAGE_SIZE) return system.dwPageSize;
    if (query == _SC_NPROCESSORS_ONLN) return system.dwNumberOfProcessors;
    if (query == _SC_PHYS_PAGES) {
        MEMORYSTATUSEX memory = {sizeof(memory)};
        if (!GlobalMemoryStatusEx(&memory)) return -1;
        uint64_t pages = memory.ullTotalPhys / system.dwPageSize;
        return pages > LONG_MAX ? LONG_MAX : (long)pages;
    }
    errno = EINVAL;
    return -1;
}

/* POSIX permits the OS to ignore this optional read-ahead hint. */
#define POSIX_MADV_SEQUENTIAL 2
static inline int posix_madvise(void *addr, size_t length, int advice)
{
    (void)addr;
    (void)length;
    return advice == POSIX_MADV_SEQUENTIAL ? 0 : EINVAL;
}

static inline int wgse_publish_index(const char *from, const char *to)
{
    /* ReplaceFile retains an existing index's access control list. Do not
       retry a failed replacement as a move that would discard that ACL. */
    if (ReplaceFileA(to, from, NULL, 0, NULL, NULL)) return 0;
    if (GetLastError() == ERROR_FILE_NOT_FOUND && MoveFileExA(from, to, 0)) return 0;
    errno = GetLastError() == ERROR_ACCESS_DENIED ? EACCES : EIO;
    return -1;
}
