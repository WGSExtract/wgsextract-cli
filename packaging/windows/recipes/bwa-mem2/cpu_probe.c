/* Build-only qualification probe. Match runsimd_win.c's BW/OS-state predicate;
 * Windows IsProcessorFeaturePresent(41) reports only AVX512F, not BW. */
#include <stdio.h>

int main(void)
{
	__builtin_cpu_init();
	return puts(__builtin_cpu_supports("avx512bw") ? "avx512bw=1" : "avx512bw=0") < 0;
}
