package library

import (
	"math"
	"testing"
)

func TestToInt64FloatBoundary(t *testing.T) {
	for _, n := range []float64{0x1p63, -0x1p63 - 2048, math.NaN(), math.Inf(1)} {
		if got, ok := toInt64(n); ok {
			t.Errorf("accepted out-of-range %v as %d", n, got)
		}
	}
	for _, n := range []float64{-0x1p63, 0x1p63 - 1024, 42} {
		if _, ok := toInt64(n); !ok {
			t.Errorf("rejected representable %v", n)
		}
	}
}
