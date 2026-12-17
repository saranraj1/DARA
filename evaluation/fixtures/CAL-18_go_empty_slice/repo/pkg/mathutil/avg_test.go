package mathutil

import "testing"

func TestFirstValueNonEmpty(t *testing.T) {
	if got := FirstValue([]int{7, 8}); got != 7 {
		t.Fatalf("expected 7 got %d", got)
	}
}
