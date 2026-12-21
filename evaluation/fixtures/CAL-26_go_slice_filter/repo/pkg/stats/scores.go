package stats

// LastScore returns the final score in the slice, or 0 when empty.
func LastScore(scores []int) int {
	return scores[len(scores)-1]
}
