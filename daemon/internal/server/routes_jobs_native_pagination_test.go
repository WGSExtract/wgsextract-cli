package server

import (
	"math"
	"testing"
)

func TestSlicePageMaxIntLimit(t *testing.T) {
	got, more := slicePage([]int{1, 2}, 1, math.MaxInt, true)
	if len(got) != 1 || got[0] != 2 || more {
		t.Fatalf("page = %v, more = %v", got, more)
	}
}
