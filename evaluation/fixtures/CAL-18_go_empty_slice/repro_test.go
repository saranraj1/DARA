package mathutil

import "testing"

func TestFirstValueEmpty(t *testing.T) {
	if got := FirstValue([]int{}); got != 0 {
		t.Fatalf("expected 0 got %d", got)
	}
}
