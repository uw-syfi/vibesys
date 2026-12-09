package gitwork

import (
	"bytes"
	"context"
	"fmt"
	"os/exec"
	"strings"

	"github.com/uw-syfi/vibesys/cli/internal/core"
)

// git runs the git program in dir and returns its standard output. Its failure carries the
// standard error.
func git(ctx context.Context, dir string, args ...string) ([]byte, error) {
	cmd := exec.CommandContext(ctx, "git", append([]string{"-C", dir, "-c", "core.hooksPath=/dev/null", "-c", "advice.detachedHead=false"}, args...)...)
	cmd.Env = append(cmd.Environ(), "GIT_TERMINAL_PROMPT=0")
	var stdout, stderr bytes.Buffer
	cmd.Stdout, cmd.Stderr = &stdout, &stderr
	if err := cmd.Run(); err != nil {
		if ctx.Err() != nil {
			return nil, ctx.Err()
		}
		return nil, fmt.Errorf("git %s: %w: %s", args[0], err, strings.TrimSpace(stderr.String()))
	}
	return stdout.Bytes(), nil
}

// hasCommit says whether the repository has the commit, named by a full id of the repository's own
// object format. It fails with core.FailureUnavailable when git cannot read the repository at all,
// and otherwise answers.
//
// git reads more spellings than the repository's own ids as naming a commit: a string of digits
// shorter than its ids as an abbreviation, one longer than them that starts with a commit's id, and
// a ref named by digits. So a valid id of the other object format can name a commit of the
// repository under an id the repository does not give it: the first 40 digits of a commit in a
// repository of SHA-256 objects, and in one of SHA-1 objects a commit's id followed by 24 more
// digits, or a branch named by 64 digits. A job keyed by such a spelling would miss the cache of the
// commit's own id, so the commit counts only when git spells what it names with as many digits as
// it was given, which is an id of the repository's object format.
func hasCommit(ctx context.Context, repository string, commit core.Commit) (bool, error) {
	if err := commit.Check("commit"); err != nil {
		return false, err
	}
	if _, err := git(ctx, repository, "rev-parse", "--git-dir"); err != nil {
		if ctx.Err() != nil {
			return false, ctx.Err()
		}
		return false, &core.Failure{Kind: core.FailureUnavailable, Message: fmt.Sprintf("%s is not a repository git can read: %v", repository, err)}
	}
	named, err := git(ctx, repository, "rev-parse", "--verify", "--quiet", string(commit)+"^{commit}")
	if err != nil {
		if ctx.Err() != nil {
			return false, ctx.Err()
		}
		return false, nil
	}
	return len(strings.TrimSpace(string(named))) == len(commit), nil
}

func noCommit(repository string, commit core.Commit) error {
	return &core.Failure{Kind: core.FailureNotFound, Message: fmt.Sprintf("commit %s is not a commit of %s", commit, repository)}
}
