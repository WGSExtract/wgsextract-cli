/* Implementations for wgse_compat.h and sys/resource.h. */
#include <windows.h>
#include <winternl.h>
#include <psapi.h>
#include <errno.h>
#include <fcntl.h>
#include <io.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>

#include "wgse_compat.h"
#include "sys/mman.h"
#include "sys/resource.h"
#include "sys/times.h"

#ifdef __MINGW32__
/* UCRT exports this function, but MinGW's stdlib.h does not declare it. */
_CRTIMP _invalid_parameter_handler __cdecl
_set_thread_local_invalid_parameter_handler(_invalid_parameter_handler handler);
#endif

/* Binary I/O, as on Unix: stdin/stdout/stderr and files opened without "b"
 * or "t" don't rewrite \n as \r\n (UCRT's binmode.o is empty, so it can't
 * do this). Runs before main(). */
__attribute__((constructor)) static void wgse_binary_io(void)
{
	_set_fmode(_O_BINARY);
	_setmode(0, _O_BINARY);
	_setmode(1, _O_BINARY);
	_setmode(2, _O_BINARY);
}

/* POSIX drand48: X(n+1) = (a * X(n) + c) mod 2^48. */
static uint64_t wgse_rand48_state = 0x1234ABCD330EULL;

static uint64_t wgse_rand48_next(void)
{
	wgse_rand48_state = (0x5DEECE66DULL * wgse_rand48_state + 0xBULL) & 0xFFFFFFFFFFFFULL;
	return wgse_rand48_state;
}

double wgse_drand48(void) { return (double)wgse_rand48_next() / 281474976710656.0; }
long wgse_lrand48(void) { return (long)(wgse_rand48_next() >> 17); }
long wgse_mrand48(void) { return (long)(int32_t)(wgse_rand48_next() >> 16); }

void wgse_srand48(long seed)
{
	wgse_rand48_state = (((uint64_t)(uint32_t)seed) << 16 | 0x330EULL) & 0xFFFFFFFFFFFFULL;
}

static uint64_t filetime_100ns(const FILETIME *ft)
{
	return (uint64_t)ft->dwHighDateTime << 32 | ft->dwLowDateTime;
}

static void filetime_to_timeval(const FILETIME *ft, struct timeval *tv)
{
	uint64_t t = filetime_100ns(ft) / 10; /* 100 ns -> us */
	tv->tv_sec = (long)(t / 1000000);
	tv->tv_usec = (long)(t % 1000000);
}

clock_t times(struct tms *buffer)
{
	FILETIME created, exited, kernel, user;
	if (buffer) {
		memset(buffer, 0, sizeof(*buffer));
		if (GetProcessTimes(GetCurrentProcess(), &created, &exited, &kernel, &user)) {
			buffer->tms_utime = (clock_t)(filetime_100ns(&user) * CLOCKS_PER_SEC / 10000000);
			buffer->tms_stime = (clock_t)(filetime_100ns(&kernel) * CLOCKS_PER_SEC / 10000000);
		}
	}
	return clock();
}

int getrusage(int who, struct rusage *usage)
{
	FILETIME created, exited, kernel, user;
	PROCESS_MEMORY_COUNTERS mem;
	if (who != RUSAGE_SELF) {
		errno = EINVAL;
		return -1;
	}
	memset(usage, 0, sizeof(*usage));
	if (GetProcessTimes(GetCurrentProcess(), &created, &exited, &kernel, &user)) {
		filetime_to_timeval(&user, &usage->ru_utime);
		filetime_to_timeval(&kernel, &usage->ru_stime);
	}
	if (GetProcessMemoryInfo(GetCurrentProcess(), &mem, sizeof(mem))) {
		usage->ru_maxrss = (long)(mem.PeakWorkingSetSize / 1024);
		usage->ru_majflt = (long)mem.PageFaultCount;
	}
	return 0;
}

static int positioned_errno(DWORD error)
{
	switch (error) {
	case ERROR_INVALID_HANDLE: return EBADF;
	case ERROR_ACCESS_DENIED:
	case ERROR_SHARING_VIOLATION: return EACCES;
	case ERROR_DISK_FULL:
	case ERROR_HANDLE_DISK_FULL: return ENOSPC;
	case ERROR_INVALID_PARAMETER:
	case ERROR_NEGATIVE_SEEK: return EINVAL;
	case ERROR_NOT_ENOUGH_MEMORY:
	case ERROR_OUTOFMEMORY: return ENOMEM;
	default: return EIO;
	}
}

/* One call moves at most 1 GiB (ReadFile/WriteFile take a DWORD count);
 * callers loop on short counts, as POSIX allows. */
#define WGSE_IO_CHUNK ((size_t)1 << 30)

static void __cdecl ignore_invalid_fd(const wchar_t *expression, const wchar_t *function,
				     const wchar_t *file, unsigned int line, uintptr_t reserved)
{
	(void)expression;
	(void)function;
	(void)file;
	(void)line;
	(void)reserved;
}

static HANDLE file_handle(int fd)
{
	_invalid_parameter_handler previous = _set_thread_local_invalid_parameter_handler(ignore_invalid_fd);
	HANDLE h = (HANDLE)_get_osfhandle(fd);
	_set_thread_local_invalid_parameter_handler(previous);
	if (h == INVALID_HANDLE_VALUE || h == (HANDLE)(intptr_t)-2) {
		errno = EBADF;
		return INVALID_HANDLE_VALUE;
	}
	return h;
}

void *mmap(void *addr, size_t length, int prot, int flags, int fd, off_t offset)
{
	(void)addr;
	if (!length || offset < 0) {
		errno = EINVAL;
		return MAP_FAILED;
	}
	if (flags & MAP_ANONYMOUS) {
		void *p = VirtualAlloc(NULL, length, MEM_RESERVE | MEM_COMMIT,
				       prot & PROT_WRITE ? PAGE_READWRITE : PAGE_READONLY);
		if (p) return p;
		errno = ENOMEM;
		return MAP_FAILED;
	}
	if (prot != PROT_READ || (flags != MAP_PRIVATE && flags != MAP_SHARED)) {
		errno = ENOSYS;
		return MAP_FAILED;
	}
	HANDLE file = file_handle(fd);
	if (file == INVALID_HANDLE_VALUE) return MAP_FAILED;
	LARGE_INTEGER size;
	if (!GetFileSizeEx(file, &size)) {
		errno = positioned_errno(GetLastError());
		return MAP_FAILED;
	}
	if (offset > size.QuadPart || length > (uint64_t)(size.QuadPart - offset)) {
		errno = EINVAL;
		return MAP_FAILED;
	}
	HANDLE mapping = CreateFileMappingW(file, NULL, PAGE_READONLY, 0, 0, NULL);
	if (!mapping) {
		errno = positioned_errno(GetLastError());
		return MAP_FAILED;
	}
	void *view = MapViewOfFile(mapping, FILE_MAP_READ, (DWORD)((uint64_t)offset >> 32),
				   (DWORD)offset, length);
	DWORD error = GetLastError();
	CloseHandle(mapping);
	if (view) return view;
	errno = error == ERROR_MAPPED_ALIGNMENT ? EINVAL : positioned_errno(error);
	return MAP_FAILED;
}

int munmap(void *addr, size_t length)
{
	MEMORY_BASIC_INFORMATION info;
	if (!length || !VirtualQuery(addr, &info, sizeof(info)) || info.AllocationBase != addr ||
	    !(info.Type == MEM_MAPPED ? UnmapViewOfFile(addr) : VirtualFree(addr, 0, MEM_RELEASE))) {
		errno = EINVAL;
		return -1;
	}
	return 0;
}

static ssize_t positioned_io(int fd, void *read_buf, const void *write_buf,
			     size_t count, off_t offset, int writing)
{
	typedef NTSTATUS (NTAPI *query_file_fn)(HANDLE, PIO_STATUS_BLOCK, PVOID,
					       ULONG, FILE_INFORMATION_CLASS);
	/* These information classes and mode bits are defined in the WDK,
	 * but are not exposed by all user-mode SDK headers. */
	enum {
		file_access_information = 8, file_mode_information = 16,
		file_write_through = 0x02, file_no_intermediate_buffering = 0x08
	};
	ACCESS_MASK granted;
	ULONG mode;
	IO_STATUS_BLOCK status;
	const DWORD access = writing ? FILE_WRITE_DATA : FILE_READ_DATA;
	int saved_errno = errno;
	HANDLE h = file_handle(fd);
	if (h == INVALID_HANDLE_VALUE) return -1;
	if (offset < 0) {
		errno = EINVAL;
		return -1;
	}
	SetLastError(ERROR_SUCCESS);
	DWORD type = GetFileType(h);
	if (type != FILE_TYPE_DISK) {
		DWORD error = GetLastError();
		errno = type == FILE_TYPE_UNKNOWN && error != ERROR_SUCCESS
			? positioned_errno(error) : ESPIPE;
		return -1;
	}
	query_file_fn query_file = (query_file_fn)(void (*)(void))
		GetProcAddress(GetModuleHandleW(L"ntdll.dll"), "NtQueryInformationFile");
	/* Reopening must not upgrade a read-only or append-only handle just
	 * because the process itself can open the file for writing. */
	if (!query_file || query_file(h, &status, &granted, sizeof(granted),
				     (FILE_INFORMATION_CLASS)file_access_information) != 0) {
		errno = EIO;
		return -1;
	}
	if (!(granted & access)) {
		errno = EBADF;
		return -1;
	}
	if (query_file(h, &status, &mode, sizeof(mode),
		       (FILE_INFORMATION_CLASS)file_mode_information) != 0) {
		errno = EIO;
		return -1;
	}
	DWORD flags = FILE_FLAG_OVERLAPPED;
	if (mode & file_write_through) flags |= FILE_FLAG_WRITE_THROUGH;
	if (mode & file_no_intermediate_buffering) flags |= FILE_FLAG_NO_BUFFERING;

	/* Even with an explicit OVERLAPPED offset, a synchronous handle moves
	 * its cursor. DuplicateHandle shares that cursor; ReOpenFile gives us
	 * an independent handle to the same file. Never fall back to seeking
	 * the original handle, even if its sharing mode prevents reopening. */
	HANDLE io = ReOpenFile(h, access | SYNCHRONIZE,
			      FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
			      flags);
	if (io == INVALID_HANDLE_VALUE) {
		errno = positioned_errno(GetLastError());
		return -1;
	}
	OVERLAPPED o = {0};
	o.Offset = (DWORD)(uint64_t)offset;
	o.OffsetHigh = (DWORD)((uint64_t)offset >> 32);
	DWORD bytes = (DWORD)(count < WGSE_IO_CHUNK ? count : WGSE_IO_CHUNK);
	DWORD done = 0;
	BOOL ok = writing ? WriteFile(io, write_buf, bytes, NULL, &o)
			  : ReadFile(io, read_buf, bytes, NULL, &o);
	DWORD error = ok ? ERROR_SUCCESS : GetLastError();
	/* This private handle has only one operation, so no event is needed. */
	if (ok || error == ERROR_IO_PENDING) {
		ok = GetOverlappedResult(io, &o, &done, TRUE);
		error = ok ? ERROR_SUCCESS : GetLastError();
	}
	CloseHandle(io);
	if (!ok && (writing || error != ERROR_HANDLE_EOF)) {
		errno = positioned_errno(error);
		return -1;
	}
	errno = saved_errno;
	return (ssize_t)done;
}

ssize_t pread(int fd, void *buf, size_t count, off_t offset)
{
	return positioned_io(fd, buf, NULL, count, offset, 0);
}

ssize_t pwrite(int fd, const void *buf, size_t count, off_t offset)
{
	return positioned_io(fd, NULL, buf, count, offset, 1);
}

ssize_t getline(char **lineptr, size_t *n, FILE *stream)
{
	const size_t max_size = (size_t)PTRDIFF_MAX + 1;
	size_t len = 0, capacity;
	int c;
	if (!lineptr || !n || !stream) {
		errno = EINVAL;
		return -1;
	}
	if (!*lineptr || *n == 0) {
		char *grown = (char *)realloc(*lineptr, 256);
		if (!grown) return -1;
		*lineptr = grown;
		*n = 256;
	}
	capacity = *n < max_size ? *n : max_size;
	/* A SAM record is hundreds of bytes: locking the CRT stream for every
	 * byte dominates samblaster's parsing. Hold the stream lock for the whole
	 * line, as POSIX getline does, and use the CRT's unlocked reader. */
	_lock_file(stream);
	while ((c = _getc_nolock(stream)) != EOF) {
		if (len + 1 >= capacity) {
			if (capacity == max_size) {
				_unlock_file(stream);
				errno = EOVERFLOW;
				return -1;
			}
			size_t size = capacity > max_size / 2 ? max_size : capacity * 2;
			char *grown = (char *)realloc(*lineptr, size);
			if (!grown) {
				_unlock_file(stream);
				return -1;
			}
			*lineptr = grown;
			*n = capacity = size;
		}
		(*lineptr)[len++] = (char)c;
		if (c == '\n') break;
	}
	const int failed = c == EOF && ferror(stream);
	_unlock_file(stream);
	if (failed || len == 0) return -1;
	(*lineptr)[len] = '\0';
	return (ssize_t)len;
}
