#ifndef WGSE_ARM64_MSVC_COMPAT_H
#define WGSE_ARM64_MSVC_COMPAT_H

#if !defined(_M_ARM64)
#error This recipe must compile native ARM64, not x64 or ARM64EC
#endif
#if defined(_M_ARM64EC) || defined(__SSE2__)
#error Emulated or hybrid x86 SIMD is not accepted
#endif
#include "wgse_msvc_types.h"
typedef int pid_t;
#define S_ISREG(mode) (((mode) & _S_IFMT) == _S_IFREG)
#include "wgse_compat.h"

#endif
