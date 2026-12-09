package gitrepo_test

import (
	"context"
	"errors"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"slices"
	"strings"
	"testing"

	"github.com/uw-syfi/vibesys/cli/internal/core"
	"github.com/uw-syfi/vibesys/cli/internal/gitrepo"
)

// history is a repository of two lines: c1, c2, c3 in a row, and s which branches off c1. The
// branch "best" starts at c1.
type history struct {
	b          gitrepo.Branches
	repository string
	c1, c2, c3 core.Commit
	s          core.Commit
	// stranger is a well-formed commit the repository does not have.
	stranger core.Commit
	// head is the commit the repository's own checkout is at.
	head core.Commit
	// The files: c2 adds a.txt, c3 changes a.txt and adds dir/b.txt, s adds s.txt, and c1 has none.
	// branchAt reads where a branch is, without the interface under test.
	branchAt func(branch string) core.Commit
}

func wantKind(t *testing.T, what string, err error, kind core.FailureKind) {
	t.Helper()
	var f *core.Failure
	if !errors.As(err, &f) || f.Kind != kind || strings.TrimSpace(f.Message) == "" {
		t.Errorf("%s: error = %v, want a failure of kind %s with a message", what, err, kind)
	}
}

// Every Branches passes the same contract, so the daemon's tests that use the fake are about the
// behavior of git.
func testBranchesContract(t *testing.T, h history) {
	ctx := context.Background()
	b := h.b

	t.Run("head", func(t *testing.T) {
		if got, err := b.Head(ctx, h.repository, "best"); err != nil || got != h.c1 {
			t.Fatalf("Head = %q, %v; want %q", got, err, h.c1)
		}
		_, err := b.Head(ctx, h.repository, "no-such-branch")
		wantKind(t, "a missing branch", err, core.FailureNotFound)
	})

	t.Run("checkout head", func(t *testing.T) {
		if got, err := b.CheckoutHead(ctx, h.repository); err != nil || got != h.head {
			t.Fatalf("CheckoutHead = %q, %v; want %q", got, err, h.head)
		}
		_, err := b.CheckoutHead(ctx, h.repository+"-with-no-commit")
		wantKind(t, "a repository with no commit", err, core.FailureNotFound)
	})

	t.Run("changed paths", func(t *testing.T) {
		cases := []struct {
			base, commit core.Commit
			want         []string
		}{
			{h.c1, h.c1, nil}, {h.c1, h.c2, []string{"a.txt"}}, {h.c2, h.c3, []string{"a.txt", "dir/b.txt"}},
			{h.c1, h.c3, []string{"a.txt", "dir/b.txt"}}, {h.c3, h.c1, []string{"a.txt", "dir/b.txt"}},
			{h.c3, h.s, []string{"a.txt", "dir/b.txt", "s.txt"}}, {h.c1, h.s, []string{"s.txt"}},
		}
		for _, tc := range cases {
			got, err := b.ChangedPaths(ctx, h.repository, tc.base, tc.commit)
			if err != nil || !slices.Equal(got, tc.want) {
				t.Errorf("ChangedPaths(%.7s, %.7s) = %v, %v; want %v", tc.base, tc.commit, got, err, tc.want)
			}
		}
		_, err := b.ChangedPaths(ctx, h.repository, h.stranger, h.c3)
		wantKind(t, "a base the repository lacks", err, core.FailureNotFound)
		_, err = b.ChangedPaths(ctx, h.repository, h.c3, h.stranger)
		wantKind(t, "a commit the repository lacks", err, core.FailureNotFound)
	})

	t.Run("ancestry", func(t *testing.T) {
		cases := []struct {
			ancestor, descendant core.Commit
			want                 bool
		}{
			{h.c1, h.c3, true}, {h.c2, h.c3, true}, {h.c3, h.c1, false}, {h.c1, h.c1, true},
			{h.s, h.c3, false}, {h.c1, h.s, true}, {h.c2, h.s, false},
		}
		for _, tc := range cases {
			got, err := b.IsAncestor(ctx, h.repository, tc.ancestor, tc.descendant)
			if err != nil || got != tc.want {
				t.Errorf("IsAncestor(%.7s, %.7s) = %v, %v; want %v", tc.ancestor, tc.descendant, got, err, tc.want)
			}
		}
		_, err := b.IsAncestor(ctx, h.repository, h.stranger, h.c3)
		wantKind(t, "a commit the repository lacks", err, core.FailureNotFound)
	})

	t.Run("fast-forward", func(t *testing.T) {
		refused := func(what string, branch string, from, to core.Commit, kind core.FailureKind, stays core.Commit) {
			t.Helper()
			wantKind(t, what, b.FastForward(ctx, h.repository, branch, from, to), kind)
			if got := h.branchAt(branch); got != stays {
				t.Errorf("%s: the branch is at %.7s, want it unmoved at %.7s", what, got, stays)
			}
		}
		refused("a missing branch", "no-such-branch", h.c1, h.c2, core.FailureNotFound, "")
		refused("a branch that is not at from", "best", h.c2, h.c3, core.FailureConflict, h.c1)
		if err := b.FastForward(ctx, h.repository, "best", h.c1, h.c3); err != nil {
			t.Fatalf("FastForward: %v", err)
		}
		if got := h.branchAt("best"); got != h.c3 {
			t.Fatalf("the branch is at %.7s, want %.7s", got, h.c3)
		}
		if err := b.FastForward(ctx, h.repository, "best", h.c1, h.c3); err != nil {
			t.Errorf("moving to where the branch already is: %v; an interrupted move must be repeatable", err)
		}
		refused("a move backwards", "best", h.c3, h.c2, core.FailureConflict, h.c3)
		refused("a side line", "best", h.c3, h.s, core.FailureConflict, h.c3)
	})
}

func TestFakeBranchesPassTheContract(t *testing.T) {
	eachFormat(t, func(t *testing.T, format objectFormat) {
		f := gitrepo.NewFakeBranches()
		c := func(n int) core.Commit { return core.Commit(fmt.Sprintf("%0*x", format.idLength, n)) }
		h := history{b: f, repository: "/repo", c1: c(1), c2: c(2), c3: c(3), s: c(4), stranger: c(99)}
		f.AddCommit("/repo", h.c1)
		f.AddCommit("/repo", h.c2, h.c1)
		f.AddCommit("/repo", h.c3, h.c2)
		f.AddCommit("/repo", h.s, h.c1)
		f.SetFiles("/repo", h.c2, map[string]string{"a.txt": "1"})
		f.SetFiles("/repo", h.c3, map[string]string{"a.txt": "2", "dir/b.txt": "1"})
		f.SetFiles("/repo", h.s, map[string]string{"s.txt": "1"})
		f.SetHead("/repo", h.c3)
		h.head = h.c3
		f.AddBranch("/repo", "best", h.c1)
		h.branchAt = func(branch string) core.Commit { got, _ := f.At("/repo", branch); return got }
		testBranchesContract(t, h)
	})
}

// git's branches of a repository of either object format pass the contract: a result branch is
// read, checked and fast-forwarded the same way whatever the length of the ids.
func TestSystemBranchesPassTheContract(t *testing.T) {
	eachFormat(t, func(t *testing.T, format objectFormat) {
		repo, err := filepath.EvalSymlinks(t.TempDir())
		if err != nil {
			t.Fatal(err)
		}
		initRepo(t, repo, format)
		write := func(name, text string) {
			full := filepath.Join(repo, filepath.FromSlash(name))
			if err := os.MkdirAll(filepath.Dir(full), 0o755); err != nil {
				t.Fatal(err)
			}
			if err := os.WriteFile(full, []byte(text), 0o644); err != nil {
				t.Fatal(err)
			}
			gitIn(t, repo, "add", name)
		}
		commit := func(msg string) core.Commit {
			gitIn(t, repo, "commit", "-q", "--allow-empty", "-m", msg)
			return headOf(t, repo, format)
		}
		h := history{b: gitrepo.System{}, repository: repo, stranger: core.Commit(strings.Repeat("ab", format.idLength/2))}
		h.c1 = commit("c1")
		write("a.txt", "1")
		h.c2 = commit("c2")
		write("a.txt", "2")
		write("dir/b.txt", "1")
		h.c3 = commit("c3")
		h.head = h.c3
		gitIn(t, repo, "checkout", "-q", "-b", "side", string(h.c1))
		write("s.txt", "1")
		h.s = commit("side")
		gitIn(t, repo, "checkout", "-q", "main")
		gitIn(t, repo, "branch", "best", string(h.c1))
		h.branchAt = func(branch string) core.Commit {
			out, err := exec.Command("git", "-C", repo, "rev-parse", "--verify", "--quiet", "refs/heads/"+branch).Output()
			if err != nil {
				return ""
			}
			return core.Commit(strings.TrimSpace(string(out)))
		}
		testBranchesContract(t, h)
	})
}

// FailNextFastForward stands for a move that did not happen: the branch stays and the next move
// goes through.
func TestFakeBranchesCanFailAMove(t *testing.T) {
	f := gitrepo.NewFakeBranches()
	a, b := core.Commit(strings.Repeat("a", 40)), core.Commit(strings.Repeat("b", 40))
	f.AddCommit("/repo", a)
	f.AddCommit("/repo", b, a)
	f.AddBranch("/repo", "best", a)
	boom := errors.New("the process died")
	f.FailNextFastForward(boom)
	if err := f.FastForward(context.Background(), "/repo", "best", a, b); !errors.Is(err, boom) {
		t.Fatalf("FastForward = %v", err)
	}
	if got, _ := f.At("/repo", "best"); got != a {
		t.Fatalf("the failed move changed the branch to %s", got)
	}
	if err := f.FastForward(context.Background(), "/repo", "best", a, b); err != nil {
		t.Fatal(err)
	}
}
