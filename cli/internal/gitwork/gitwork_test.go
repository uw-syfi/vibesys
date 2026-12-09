package gitwork_test

import (
	"context"
	"errors"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"syscall"
	"testing"

	"github.com/uw-syfi/vibesys/cli/internal/core"
	"github.com/uw-syfi/vibesys/cli/internal/gitwork"
	"github.com/uw-syfi/vibesys/cli/internal/task"
	"github.com/uw-syfi/vibesys/cli/internal/task/tasktest"
)

func gitIn(t *testing.T, dir string, args ...string) string {
	t.Helper()
	cmd := exec.Command("git", append([]string{"-C", dir, "-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false"}, args...)...)
	out, err := cmd.CombinedOutput()
	if err != nil {
		t.Fatalf("git %v: %v\n%s", args, err, out)
	}
	return strings.TrimSpace(string(out))
}

// objectFormat is one of git's two object formats, which a repository is made with (git init
// --object-format), and the length of a full commit id in it.
type objectFormat struct {
	name     string
	idLength int
}

// objectFormats are both: a job reads its task and gets its checkout from a repository of either.
var objectFormats = []objectFormat{{"sha1", 40}, {"sha256", 64}}

// eachFormat runs the test once in each object format, as a subtest named for it.
func eachFormat(t *testing.T, test func(t *testing.T, format objectFormat)) {
	for _, format := range objectFormats {
		t.Run(format.name, func(t *testing.T) { test(t, format) })
	}
}

// newRepo makes a repository of SHA-1 objects whose one commit has the files.
func newRepo(t *testing.T, files task.Tree) (string, core.Commit) {
	t.Helper()
	return newRepoOf(t, objectFormats[0], files)
}

// newRepoOf makes a repository of the object format whose one commit has the files.
func newRepoOf(t *testing.T, format objectFormat, files task.Tree) (string, core.Commit) {
	t.Helper()
	dir, err := filepath.EvalSymlinks(t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	gitIn(t, dir, "init", "-q", "-b", "main", "--object-format="+format.name)
	for p, f := range files {
		full := filepath.Join(dir, filepath.FromSlash(p))
		if err := os.MkdirAll(filepath.Dir(full), 0o755); err != nil {
			t.Fatal(err)
		}
		if f.IsLink() {
			if err := os.Symlink(filepath.FromSlash(f.Link), full); err != nil {
				t.Fatal(err)
			}
			continue
		}
		mode := os.FileMode(0o644)
		if f.Executable {
			mode = 0o755
		}
		if err := os.WriteFile(full, f.Data, mode); err != nil {
			t.Fatal(err)
		}
	}
	gitIn(t, dir, "add", "-A")
	gitIn(t, dir, "commit", "-q", "--allow-empty", "-m", "first")
	commit := core.Commit(gitIn(t, dir, "rev-parse", "HEAD"))
	if len(commit) != format.idLength {
		t.Fatalf("a commit of a repository of %s objects is %q", format.name, commit)
	}
	return dir, commit
}

func TestTasksPassTheSourceContract(t *testing.T) {
	eachFormat(t, func(t *testing.T, format objectFormat) {
		tasktest.Run(t, tasktest.Rig{
			Make: func(t *testing.T, files task.Tree) (task.Source, string, core.Commit) {
				repo, commit := newRepoOf(t, format, files)
				return gitwork.Tasks{}, repo, commit
			},
			Missing: core.Commit(strings.Repeat("f", format.idLength)),
		})
	})
}

// The task of a commit is the task as committed: edits and untracked files in the working tree, and
// a later commit, change nothing about it.
func TestTasksReadTheCommitAndNotTheWorkingTree(t *testing.T) {
	eachFormat(t, testTasksReadTheCommitAndNotTheWorkingTree)
}

func testTasksReadTheCommitAndNotTheWorkingTree(t *testing.T, format objectFormat) {
	repo, commit := newRepoOf(t, format, tasktest.Files("t"))
	ctx := context.Background()
	before, err := gitwork.Tasks{}.Task(ctx, repo, commit, "t")
	if err != nil {
		t.Fatal(err)
	}
	check := filepath.Join(repo, ".vibesys/tasks/t/check.sh")
	if err := os.WriteFile(check, []byte("#!/bin/sh\nexit 7\n"), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(repo, ".vibesys/tasks/t/untracked"), []byte("x"), 0o644); err != nil {
		t.Fatal(err)
	}
	if got, err := (gitwork.Tasks{}).Task(ctx, repo, commit, "t"); err != nil || got.Version != before.Version {
		t.Fatalf("a dirty working tree changed the task: %v, %v", got.Version, err)
	}
	gitIn(t, repo, "commit", "-q", "-a", "-m", "edit")
	later := core.Commit(gitIn(t, repo, "rev-parse", "HEAD"))
	if got, err := (gitwork.Tasks{}).Task(ctx, repo, later, "t"); err != nil || got.Version == before.Version {
		t.Fatalf("the edited commit has the same task version: %v", err)
	}
	if got, err := (gitwork.Tasks{}).Task(ctx, repo, commit, "t"); err != nil || got.Version != before.Version {
		t.Fatalf("the first commit's task changed: %v", err)
	}
}

func TestTasksRefuseARepositoryGitCannotRead(t *testing.T) {
	var f *core.Failure
	_, err := gitwork.Tasks{}.Task(context.Background(), t.TempDir(), core.Commit(strings.Repeat("a", 40)), "t")
	if !errors.As(err, &f) || f.Kind != core.FailureUnavailable {
		t.Fatalf("err = %v, want unavailable", err)
	}
}

func TestACheckoutHasTheCommittedFilesAndNothingElse(t *testing.T) {
	eachFormat(t, testACheckoutHasTheCommittedFilesAndNothingElse)
}

func testACheckoutHasTheCommittedFilesAndNothingElse(t *testing.T, format objectFormat) {
	files := tasktest.Files("t")
	files[".vibesys/tasks/t/inside"] = task.File{Link: "check.sh"}
	files[".vibesys/tasks/t/outside"] = task.File{Link: "/tmp/made-when-the-task-runs"}
	repo, commit := newRepoOf(t, format, files)
	if err := os.WriteFile(filepath.Join(repo, "src/main.c"), []byte("dirty"), 0o644); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(repo, "untracked.txt"), []byte("u"), 0o644); err != nil {
		t.Fatal(err)
	}
	base, _ := filepath.EvalSymlinks(t.TempDir())
	co, remove, err := gitwork.Checkouts{Base: base}.Checkout(context.Background(), repo, commit)
	if err != nil {
		t.Fatal(err)
	}
	if co.Commit != commit || !filepath.IsAbs(co.Dir) || !strings.HasPrefix(co.Dir, base) {
		t.Fatalf("checkout = %+v", co)
	}
	got, err := os.ReadFile(filepath.Join(co.Dir, "src/main.c"))
	if err != nil || string(got) != string(files["src/main.c"].Data) {
		t.Errorf("the checkout has %q, %v; want the committed file", got, err)
	}
	if _, err := os.Stat(filepath.Join(co.Dir, "untracked.txt")); !errors.Is(err, os.ErrNotExist) {
		t.Errorf("an untracked file is in the checkout: %v", err)
	}
	info, err := os.Stat(filepath.Join(co.Dir, ".vibesys/tasks/t/check.sh"))
	if err != nil || info.Mode()&0o111 == 0 {
		t.Errorf("the executable bit was lost: %v, %v", info, err)
	}
	// A task with no image runs here, so every link is in the checkout as the commit holds it.
	for _, rel := range []string{"inside", "outside"} {
		p := ".vibesys/tasks/t/" + rel
		if target, err := os.Readlink(filepath.Join(co.Dir, p)); err != nil || target != files[p].Link {
			t.Errorf("the checkout's %s links to %q (%v), want %q", p, target, err, files[p].Link)
		}
	}
	if head := gitIn(t, co.Dir, "rev-parse", "HEAD"); head != string(commit) {
		t.Errorf("HEAD = %s, want %s", head, commit)
	}
	remove()
	remove() // idempotent
	if entries, _ := os.ReadDir(base); len(entries) != 0 {
		t.Errorf("a removed checkout left %v", entries)
	}
	// The repository is as it was: its work tree is still dirty in the same two ways, and it has no
	// worktree entry for the checkout.
	if status := gitIn(t, repo, "status", "--porcelain"); !strings.Contains(status, "main.c") || !strings.Contains(status, "untracked.txt") {
		t.Errorf("status = %q", status)
	}
	if list := gitIn(t, repo, "worktree", "list", "--porcelain"); strings.Count(list, "worktree ") != 1 {
		t.Errorf("worktrees = %q", list)
	}
}

func TestACheckoutOfACommitNoBranchReaches(t *testing.T) {
	repo, first := newRepo(t, tasktest.Files("t"))
	gitIn(t, repo, "checkout", "-q", "--detach", string(first))
	if err := os.WriteFile(filepath.Join(repo, "extra.txt"), []byte("e"), 0o644); err != nil {
		t.Fatal(err)
	}
	gitIn(t, repo, "add", "-A")
	gitIn(t, repo, "commit", "-q", "-m", "loose")
	loose := core.Commit(gitIn(t, repo, "rev-parse", "HEAD"))
	// The commit was made on a detached HEAD, so main still points at the first commit; moving off it
	// leaves the commit named by no branch and no tag.
	gitIn(t, repo, "checkout", "-q", "main")
	co, remove, err := gitwork.Checkouts{Base: t.TempDir()}.Checkout(context.Background(), repo, loose)
	if err != nil {
		t.Fatal(err)
	}
	defer remove()
	if _, err := os.Stat(filepath.Join(co.Dir, "extra.txt")); err != nil {
		t.Errorf("the checkout of a commit no branch reaches lacks its file: %v", err)
	}
}

// A checkout is made whichever file system the repository and the checkouts are on. A clone that
// forces hard links from the repository's objects fails when they are on different ones, which is
// what happens when TMPDIR is on a disk of its own.
func TestACheckoutIsMadeWhenTheRepositoryIsOnAnotherFileSystem(t *testing.T) {
	repo, commit := newRepo(t, tasktest.Files("t"))
	base := onAnotherFileSystem(t, repo)
	co, remove, err := gitwork.Checkouts{Base: base}.Checkout(context.Background(), repo, commit)
	if err != nil {
		t.Fatal(err)
	}
	defer remove()
	if head := gitIn(t, co.Dir, "rev-parse", "HEAD"); head != string(commit) {
		t.Errorf("HEAD = %s, want %s", head, commit)
	}
	if _, err := os.Stat(filepath.Join(co.Dir, "src/main.c")); err != nil {
		t.Errorf("the checkout lacks a committed file: %v", err)
	}
}

// onAnotherFileSystem returns a new directory on a different file system than dir is on. The test
// skips on a machine where every place it may write is on one file system, because it has nothing
// to say there.
func onAnotherFileSystem(t *testing.T, dir string) string {
	t.Helper()
	// The device number is a different integer type on different systems, so it is compared as text.
	device := func(path string) (string, bool) {
		var st syscall.Stat_t
		if err := syscall.Stat(path, &st); err != nil {
			return "", false
		}
		return fmt.Sprint(st.Dev), true
	}
	here, ok := device(dir)
	if !ok {
		t.Fatalf("cannot stat %s", dir)
	}
	for _, candidate := range []string{"/dev/shm", "/tmp", "/var/tmp", "/run", "/mnt"} {
		if there, ok := device(candidate); !ok || there == here {
			continue
		}
		made, err := os.MkdirTemp(candidate, "vibesys-gitwork-test-")
		if err != nil {
			continue
		}
		t.Cleanup(func() { _ = os.RemoveAll(made) })
		return made
	}
	t.Skip("every directory this test may write to is on one file system")
	return ""
}

func TestACheckoutFailsAsTheInterfaceSays(t *testing.T) {
	eachFormat(t, testACheckoutFailsAsTheInterfaceSays)
}

func testACheckoutFailsAsTheInterfaceSays(t *testing.T, format objectFormat) {
	repo, _ := newRepoOf(t, format, tasktest.Files("t"))
	base := t.TempDir()
	cases := map[string]struct {
		repo   string
		commit core.Commit
		want   core.FailureKind
	}{
		"a commit the repository lacks": {repo, core.Commit(strings.Repeat("f", format.idLength)), core.FailureNotFound},
		"a repository git cannot read":  {t.TempDir(), core.Commit(strings.Repeat("a", format.idLength)), core.FailureUnavailable},
		"a commit that is not a commit": {repo, core.Commit("main"), core.FailureInvalidInput},
		"an abbreviated commit":         {repo, core.Commit("abcdef12"), core.FailureInvalidInput},
	}
	for name, c := range cases {
		t.Run(name, func(t *testing.T) {
			_, _, err := gitwork.Checkouts{Base: base}.Checkout(context.Background(), c.repo, c.commit)
			var f *core.Failure
			if !errors.As(err, &f) || f.Kind != c.want {
				t.Fatalf("err = %v, want %s", err, c.want)
			}
			if entries, _ := os.ReadDir(base); len(entries) != 0 {
				t.Errorf("a failed checkout left %v", entries)
			}
		})
	}
	ctx, cancel := context.WithCancel(context.Background())
	cancel()
	if _, _, err := (gitwork.Checkouts{Base: base}).Checkout(ctx, repo, core.Commit(strings.Repeat("a", 40))); err == nil {
		t.Error("a cancelled context made a checkout")
	}
	if entries, _ := os.ReadDir(base); len(entries) != 0 {
		t.Errorf("left %v", entries)
	}
}

// A job reads its task and gets its checkout only by a full id of the repository's own object
// format. git reads other spellings as naming a commit: in a repository of SHA-256 objects the first
// 40 digits of a commit are an abbreviation of it, and in one of SHA-1 objects a commit's 40 digits
// followed by 24 more, or a branch named by 64 digits, name the commit. Each is a valid id of the
// other format, and a job keyed by it would miss every result saved under the commit's own id, so
// each is not a commit of the repository, exactly as a commit it lacks is not, and no checkout is
// made for it.
func TestAnIDOfTheOtherObjectFormatIsNotACommitOfTheRepository(t *testing.T) {
	eachFormat(t, func(t *testing.T, format objectFormat) {
		repo, commit := newRepoOf(t, format, tasktest.Files("t"))
		var spellings []core.Commit
		if format.idLength == 64 {
			spellings = append(spellings, commit[:40])
		} else {
			padded := commit + core.Commit(strings.Repeat("0", 24))
			named := core.Commit(strings.Repeat("ab", 32))
			gitIn(t, repo, "branch", string(named), string(commit))
			spellings = append(spellings, padded, named)
		}
		ctx := context.Background()
		for _, other := range spellings {
			if !other.Valid() {
				t.Fatalf("%q is not a valid id of either format, so it asks nothing of the repository", other)
			}
			if got := gitIn(t, repo, "rev-parse", "--verify", string(other)+"^{commit}"); got != string(commit) {
				t.Fatalf("git reads %q as %q, not as the commit %s: the case is not the one this test is about", other, got, commit)
			}
			base := t.TempDir()
			_, _, err := gitwork.Checkouts{Base: base}.Checkout(ctx, repo, other)
			wantNotFound(t, "Checkout of "+string(other), err)
			if entries, _ := os.ReadDir(base); len(entries) != 0 {
				t.Errorf("a refused checkout of %q left %v", other, entries)
			}
			_, err = gitwork.Tasks{}.Task(ctx, repo, other, "t")
			wantNotFound(t, "Task at "+string(other), err)
			_, err = gitwork.Tasks{}.Files(ctx, repo, other, []string{"."})
			wantNotFound(t, "Files at "+string(other), err)
		}
		// The commit's own id reads the task, as it always did.
		if _, err := (gitwork.Tasks{}).Task(ctx, repo, commit, "t"); err != nil {
			t.Fatalf("Task at the commit's own id: %v", err)
		}
	})
}

func wantNotFound(t *testing.T, what string, err error) {
	t.Helper()
	var f *core.Failure
	if !errors.As(err, &f) || f.Kind != core.FailureNotFound {
		t.Errorf("%s: err = %v, want not_found", what, err)
	}
}
