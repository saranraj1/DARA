package stats

import "testing"

func TestLastScoreEmptyReturnsZero(t *testing.T) {
	if got := LastScore([]int{}); got != 0 {
		t.Fatalf("expected 0, got %d", got)
	}
}
