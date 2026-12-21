package stats

import "testing"

func TestLastScoreNonEmpty(t *testing.T) {
	if got := LastScore([]int{10, 20, 30}); got != 30 {
		t.Fatalf("expected 30, got %d", got)
	}
}
