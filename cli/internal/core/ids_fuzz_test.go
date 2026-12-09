package core_test

import (
	"errors"
	"strings"
	"testing"

	"github.com/uw-syfi/vibesys/cli/internal/core"
)

// isFullCommitID is the rule written out once more, apart from the code: a full commit id is 40
// lowercase hexadecimal digits (git's SHA-1 object format) or 64 (its SHA-256 one).
func isFullCommitID(s string) bool {
	return (len(s) == 40 || len(s) == 64) && strings.Trim(s, "0123456789abcdef") == ""
}

// FuzzCommitValid feeds the full-commit-id check any bytes. A commit it accepts is exactly 40 or 64
// lowercase hex digits, so nothing else can reach a git command line as a commit, and it accepts
// every such string, so a commit of a repository of SHA-256 objects is never refused. Check agrees
// with Valid and names the field in what it refuses.
func FuzzCommitValid(f *testing.F) {
	for _, seed := range []string{
		"", "HEAD", "main",
		strings.Repeat("a", 40), strings.Repeat("A", 40), strings.Repeat("a", 39), strings.Repeat("a", 41), "-" + strings.Repeat("a", 39), strings.Repeat("g", 40),
		strings.Repeat("b", 64), strings.Repeat("B", 64), strings.Repeat("b", 63), strings.Repeat("b", 65), "-" + strings.Repeat("b", 63), strings.Repeat("g", 64),
		strings.Repeat("c", 52),
	} {
		f.Add(seed)
	}
	f.Fuzz(func(t *testing.T, s string) {
		c := core.Commit(s)
		if got, want := c.Valid(), isFullCommitID(s); got != want {
			t.Fatalf("Commit(%q).Valid() = %v, want %v: a full commit id is 40 or 64 lowercase hex digits", s, got, want)
		}
		err := c.Check("spec.commit")
		if c.Valid() {
			if err != nil {
				t.Fatalf("Commit(%q).Check = %v for a valid commit", s, err)
			}
			return
		}
		var f *core.Failure
		if !errors.As(err, &f) || f.Kind != core.FailureInvalidInput || !strings.HasPrefix(f.Message, "spec.commit: ") {
			t.Fatalf("Commit(%q).Check = %v, want invalid_input naming spec.commit", s, err)
		}
	})
}
