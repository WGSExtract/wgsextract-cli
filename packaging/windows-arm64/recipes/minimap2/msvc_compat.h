#ifndef WGSE_MINIMAP2_ARM64_MSVC_H
#define WGSE_MINIMAP2_ARM64_MSVC_H

#if !defined(_M_ARM64) || defined(_M_ARM64EC)
#error Native ARM64 code generation is required
#endif
#include "wgse_msvc_types.h"
#define fseeko _fseeki64
#define ftello _ftelli64
#include "wgse_compat.h"

#endif
