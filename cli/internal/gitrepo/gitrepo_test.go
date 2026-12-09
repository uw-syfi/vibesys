package gitrepo_test

import (
	"context"
	"errors"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"

	"github.com/uw-syfi/vibesys/cli/internal/core"
	"github.com/uw-syfi/vibesys/cli/internal/gitrepo"
)

func gitIn(t *testing.T, dir string, args ...string) string {
	t.Helper()
	cmd := exec.Command("git", append([]string{"-C", dir, "-c", "user.name=t", "-c", "user.email=t@example.com"}, args...)...)
	out, err := cmd.Output()
	if err != nil {
		t.Fatalf("git %v: %v", args, err)
	}
	return string(out)
}

// objectFormat is one of git's two object formats, which a repository is made with (git init
// --object-format), and the length of a full commit id in it.
type objectFormat struct {
	name     string
	idLength int
}

// objectFormats are both: every test of a real repository runs in a repository of each, since a
// project may be made with either and the tool must not care which.
var objectFormats = []objectFormat{{"sha1", 40}, {"sha256", 64}}

// eachFormat runs the test once in each object format, as a subtest named for it.
func eachFormat(t *testing.T, test func(t *testing.T, format objectFormat)) {
	for _, format := range objectFormats {
		t.Run(format.name, func(t *testing.T) { test(t, format) })
	}
}

// initRepo makes a repository of the object format in dir, on branch main, and checks that git
// made it in that format.
func initRepo(t *testing.T, dir string, format objectFormat) {
	t.Helper()
	gitIn(t, dir, "init", "-q", "-b", "main", "--object-format="+format.name)
	if got := strings.TrimSpace(gitIn(t, dir, "rev-parse", "--show-object-format")); got != format.name {
		t.Fatalf("git made a repository of object format %q, want %q", got, format.name)
	}
}

// headOf is the full commit the work tree at dir is at, as git spells it.
func headOf(t *testing.T, dir string, format objectFormat) core.Commit {
	t.Helper()
	head := core.Commit(strings.TrimSpace(gitIn(t, dir, "rev-parse", "HEAD")))
	if len(head) != format.idLength || !head.Valid() {
		t.Fatalf("HEAD of a repository of %s objects is %q, want a full commit id of %d digits", format.name, head, format.idLength)
	}
	return head
}

// System answers from a real repository of either object format: the root from a subdirectory, a
// branch and an abbreviated hash as the full commit, and a revision that is not there as not found.
// In a repository of SHA-256 objects the first 40 digits of a commit are an abbreviation like any
// other, and name the commit's full 64-digit id.
func TestSystemAnswersFromARealRepository(t *testing.T) {
	eachFormat(t, func(t *testing.T, format objectFormat) {
		repo, err := filepath.EvalSymlinks(t.TempDir())
		if err != nil {
			t.Fatal(err)
		}
		initRepo(t, repo, format)
		gitIn(t, repo, "commit", "-q", "--allow-empty", "-m", "first")
		sub := filepath.Join(repo, "a", "b")
		if err := os.MkdirAll(sub, 0o755); err != nil {
			t.Fatal(err)
		}
		full := headOf(t, repo, format)

		g := gitrepo.System{}
		ctx := context.Background()
		for _, dir := range []string{repo, sub} {
			if got, err := g.Resolve(ctx, dir); err != nil || got != core.Repository(repo) {
				t.Fatalf("Resolve(%s) = %q, %v; want %q", dir, got, err, repo)
			}
		}
		for _, rev := range []string{"HEAD", "main", string(full), string(full)[:8], string(full)[:12], string(full)[:40]} {
			got, err := g.Commit(ctx, repo, rev)
			if err != nil || got != full {
				t.Errorf("Commit(%q) = %q, %v; want %q", rev, got, err, full)
			}
		}
		// A full id of either length that no commit of the repository starts with names nothing.
		for _, rev := range []string{"no-such-branch", strings.Repeat("e", 40), strings.Repeat("e", 64)} {
			_, err = g.Commit(ctx, repo, rev)
			var f *core.Failure
			if !errors.As(err, &f) || f.Kind != core.FailureNotFound {
				t.Fatalf("Commit of the missing revision %q = %v, want not_found", rev, err)
			}
		}
		var f *core.Failure
		_, err = g.Commit(ctx, repo, "--output=/tmp/x")
		if !errors.As(err, &f) || f.Kind != core.FailureInvalidInput {
			t.Fatalf("Commit of an option = %v, want invalid_input", err)
		}
		if _, err := g.Resolve(ctx, t.TempDir()); !errors.As(err, &f) || f.Kind != core.FailureInvalidInput {
			t.Fatalf("Resolve outside a repository = %v, want invalid_input", err)
		}
		if _, err := g.Resolve(ctx, "relative/dir"); !errors.As(err, &f) || f.Kind != core.FailureInvalidInput {
			t.Fatalf("Resolve of a relative path = %v, want invalid_input", err)
		}
		if _, err := g.Resolve(ctx, filepath.Join(repo, "no-such-dir")); !errors.As(err, &f) || f.Kind != core.FailureInvalidInput {
			t.Fatalf("Resolve of a directory that does not exist = %v, want invalid_input", err)
		}
	})
}

// A directory that cannot be read may be right, as on a mount that is away: that is unavailable,
// which a caller tries again, and not invalid input, which says the path is wrong.
func TestSystemSaysADirectoryItCannotReadIsUnavailable(t *testing.T) {
	if os.Getuid() == 0 {
		t.Skip("permissions do not stop root")
	}
	locked := filepath.Join(t.TempDir(), "locked")
	if err := os.Mkdir(locked, 0o700); err != nil {
		t.Fatal(err)
	}
	if err := os.Chmod(locked, 0); err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { os.Chmod(locked, 0o700) })
	var f *core.Failure
	if _, err := (gitrepo.System{}).Resolve(context.Background(), filepath.Join(locked, "repo")); !errors.As(err, &f) || f.Kind != core.FailureUnavailable {
		t.Fatalf("Resolve under a directory that cannot be read = %v, want unavailable", err)
	}
}

// Every linked worktree of a repository, and every directory inside one, resolves to the
// repository's main worktree, through a symbolic link too, and reads the same commits.
func TestSystemResolvesLinkedWorktreesToOneRepository(t *testing.T) {
	eachFormat(t, func(t *testing.T, format objectFormat) {
		base, err := filepath.EvalSymlinks(t.TempDir())
		if err != nil {
			t.Fatal(err)
		}
		repo := filepath.Join(base, "main")
		if err := os.Mkdir(repo, 0o755); err != nil {
			t.Fatal(err)
		}
		initRepo(t, repo, format)
		gitIn(t, repo, "commit", "-q", "--allow-empty", "-m", "first")
		full := headOf(t, repo, format)
		linked := filepath.Join(base, "linked")
		gitIn(t, repo, "worktree", "add", "-q", "-b", "other", linked)
		nested := filepath.Join(linked, "deep", "er")
		if err := os.MkdirAll(nested, 0o755); err != nil {
			t.Fatal(err)
		}
		alias := filepath.Join(base, "alias")
		if err := os.Symlink(linked, alias); err != nil {
			t.Fatal(err)
		}
		g := gitrepo.System{}
		ctx := context.Background()
		for _, dir := range []string{repo, linked, nested, alias} {
			got, err := g.Resolve(ctx, dir)
			if err != nil || got != core.Repository(repo) {
				t.Errorf("Resolve(%s) = %q, %v; want %q", dir, got, err, repo)
			}
			if c, err := g.Commit(ctx, dir, "main"); err != nil || c != full {
				t.Errorf("Commit(%s, main) = %q, %v; want %q", dir, c, err, full)
			}
		}
		bare := filepath.Join(base, "bare.git")
		gitIn(t, base, "clone", "-q", "--bare", repo, bare)
		if got, err := g.Resolve(ctx, bare); err != nil || got != core.Repository(bare) {
			t.Errorf("Resolve(bare) = %q, %v; want %q", got, err, bare)
		}
	})
}

func TestFakeResolvesLikeGit(t *testing.T) {
	for _, full := range []core.Commit{
		"0123456789abcdef0123456789abcdef01234567",
		"0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef",
	} {
		g := gitrepo.NewFake()
		g.AddRepo("/work/repo", map[string]core.Commit{"HEAD": full})
		ctx := context.Background()
		g.AddWorktree("/work/linked", "/work/repo", nil)
		for _, dir := range []string{"/work/repo", "/work/repo/sub/dir", "/work/linked", "/work/linked/x"} {
			if got, err := g.Resolve(ctx, dir); err != nil || got != "/work/repo" {
				t.Fatalf("Resolve(%s) = %q, %v", dir, got, err)
			}
			for _, rev := range []string{"HEAD", string(full), string(full)[:7], string(full)[:40]} {
				if got, err := g.Commit(ctx, dir, rev); err != nil || got != full {
					t.Errorf("Commit(%s, %q) = %q, %v", dir, rev, got, err)
				}
			}
		}
		for _, dir := range []string{"/elsewhere", "/work", "work/repo"} {
			if _, err := g.Resolve(ctx, dir); err == nil {
				t.Fatalf("Resolve(%s) outside every repository succeeded", dir)
			}
		}
		// A full id of the other object format's length is not taken for a commit of this one.
		other := strings.Repeat("e", 104-len(full))
		for _, rev := range []string{"nope", other} {
			if _, err := g.Commit(ctx, "/work/repo", rev); err == nil {
				t.Fatalf("the unknown revision %q resolved", rev)
			}
		}
	}
}

// The Fake and git agree on what names a commit in a repository of either object format: the
// commit's full id and every abbreviation of it name the commit, and a string of digits of the other
// format's length that starts no commit names nothing. Above all, a full id of the other format's
// length is not taken for an id of this one: 40 digits are an abbreviation in a repository of SHA-256
// objects. (The Fake does not hold every commit of a repository, only those it was told of, so a full
// id of the repository's own length always names itself there; that is not asked here.)
func TestFakeAndGitAgreeOnWhatNamesACommit(t *testing.T) {
	eachFormat(t, func(t *testing.T, format objectFormat) {
		repo, err := filepath.EvalSymlinks(t.TempDir())
		if err != nil {
			t.Fatal(err)
		}
		initRepo(t, repo, format)
		gitIn(t, repo, "commit", "-q", "--allow-empty", "-m", "first")
		first := headOf(t, repo, format)
		gitIn(t, repo, "commit", "-q", "--allow-empty", "-m", "second")
		second := headOf(t, repo, format)
		fake := gitrepo.NewFake()
		fake.AddRepo(repo, map[string]core.Commit{"HEAD": second, "main": second, "HEAD~1": first})

		otherLength := 104 - format.idLength
		probes := []string{"HEAD", "main", "HEAD~1", "nope", strings.Repeat("e", otherLength)}
		for _, c := range []core.Commit{first, second} {
			// Abbreviations long enough that two commits never share one, so git and the Fake never
			// differ on an ambiguous one by chance, and the full id.
			for _, n := range []int{12, 20, 39, 40, 41, 63, 64} {
				if n <= len(c) {
					probes = append(probes, string(c)[:n])
				}
			}
		}
		ctx := context.Background()
		for _, rev := range probes {
			want, wantErr := gitrepo.System{}.Commit(ctx, repo, rev)
			got, gotErr := fake.Commit(ctx, repo, rev)
			if got != want || (gotErr == nil) != (wantErr == nil) {
				t.Errorf("Commit(%q): the Fake answers %q, %v; git answers %q, %v", rev, got, gotErr, want, wantErr)
			}
		}
	})
}

// callerCase is one revision a caller names and the commit it must resolve to.
type callerCase struct {
	cwd, revision string
	want          core.Commit
}

// checkCallerCommits holds CallerCommit, with repository naming the main checkout, to cases.
func checkCallerCommits(t *testing.T, g gitrepo.Revisions, repository string, cases []callerCase) {
	t.Helper()
	for _, c := range cases {
		got, err := gitrepo.CallerCommit(context.Background(), g, repository, c.cwd, c.revision)
		if err != nil || got != c.want {
			t.Errorf("CallerCommit(%s, cwd %s, %q) = %q, %v; want %q", repository, c.cwd, c.revision, got, err, c.want)
		}
	}
}

// A caller in a linked worktree of the repository it names reads HEAD and what is relative to it
// as that worktree has them, from any directory in it; a full commit and a branch read the same
// anywhere; and a caller outside the repository reads the repository's own checkout.
func TestSystemCallerCommitReadsHEADInTheCallersWorktree(t *testing.T) {
	eachFormat(t, func(t *testing.T, format objectFormat) {
		base, err := filepath.EvalSymlinks(t.TempDir())
		if err != nil {
			t.Fatal(err)
		}
		repo := filepath.Join(base, "main")
		if err := os.Mkdir(repo, 0o755); err != nil {
			t.Fatal(err)
		}
		initRepo(t, repo, format)
		gitIn(t, repo, "commit", "-q", "--allow-empty", "-m", "first")
		first := headOf(t, repo, format)
		gitIn(t, repo, "commit", "-q", "--allow-empty", "-m", "main second")
		mainHead := headOf(t, repo, format)
		linked := filepath.Join(base, "linked")
		gitIn(t, repo, "worktree", "add", "-q", "-b", "feature", linked, string(first))
		gitIn(t, linked, "commit", "-q", "--allow-empty", "-m", "feature second")
		linkedHead := headOf(t, linked, format)
		nested := filepath.Join(linked, "deep")
		if err := os.Mkdir(nested, 0o755); err != nil {
			t.Fatal(err)
		}
		other := filepath.Join(base, "other")
		if err := os.Mkdir(other, 0o755); err != nil {
			t.Fatal(err)
		}
		initRepo(t, other, format)
		gitIn(t, other, "commit", "-q", "--allow-empty", "-m", "unrelated")
		outside := t.TempDir()

		checkCallerCommits(t, gitrepo.System{}, repo, []callerCase{
			{linked, "HEAD", linkedHead},
			{nested, "HEAD", linkedHead},
			{linked, "@", linkedHead},
			{linked, "HEAD~1", first},
			{linked, string(mainHead), mainHead},
			{linked, string(mainHead)[:12], mainHead},
			{linked, "main", mainHead},
			{linked, "feature", linkedHead},
			{repo, "HEAD", mainHead},
			{repo, "HEAD~1", first},
			{outside, "HEAD", mainHead},
			{other, "HEAD", mainHead},
			{"", "HEAD", mainHead},
		})
	})
}

// The Fake reads a caller's revisions as git does, given a worktree's own HEAD.
func TestFakeCallerCommitReadsHEADInTheCallersWorktree(t *testing.T) {
	first, mainHead, linkedHead := core.Commit(strings.Repeat("1", 40)), core.Commit(strings.Repeat("2", 40)), core.Commit(strings.Repeat("3", 40))
	g := gitrepo.NewFake()
	g.AddRepo("/work/repo", map[string]core.Commit{"HEAD": mainHead, "@": mainHead, "HEAD~1": first, "main": mainHead, "feature": linkedHead})
	g.AddWorktree("/work/linked", "/work/repo", map[string]core.Commit{"HEAD": linkedHead, "@": linkedHead, "HEAD~1": first})
	g.AddRepo("/work/other", map[string]core.Commit{"HEAD": first})
	checkCallerCommits(t, g, "/work/repo", []callerCase{
		{"/work/linked", "HEAD", linkedHead},
		{"/work/linked/deep", "HEAD", linkedHead},
		{"/work/linked", "@", linkedHead},
		{"/work/linked", "HEAD~1", first},
		{"/work/linked", string(mainHead), mainHead},
		{"/work/linked", "main", mainHead},
		{"/work/linked", "feature", linkedHead},
		{"/work/repo", "HEAD", mainHead},
		{"/elsewhere", "HEAD", mainHead},
		{"/work/other", "HEAD", mainHead},
		{"", "HEAD", mainHead},
	})
}
