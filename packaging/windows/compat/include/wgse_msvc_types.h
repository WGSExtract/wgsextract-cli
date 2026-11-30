#ifndef WGSE_MSVC_TYPES_H
#define WGSE_MSVC_TYPES_H

#include <stdint.h>
#include <stddef.h>
#include <sys/types.h>
#include <sys/stat.h>
#include <malloc.h>

typedef intptr_t ssize_t;
typedef int64_t wgse_off_t;
#define off_t wgse_off_t
#define alloca _alloca

#endif
