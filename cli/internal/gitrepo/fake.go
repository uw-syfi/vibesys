package gitrepo

import (
	"context"
	"fmt"
	"path/filepath"
	"strings"
	"sync"

	"github.com/uw-syfi/vibesys/cli/internal/core"
)

// Fake is Git and Resolver over repositories described in memory: repositories with their
// revisions, and linked worktrees of them. It is a real implementation that tests of the command
// line and of the daemon use, so none of them depends on the developer's repositories. It is as
// strict as git: a directory in no repository it was told of is in no repository, and a full commit
// id names itself only in a repository whose ids have its length.
type Fake struct {
	mu    sync.Mutex
	repos map[string]map[string]core.Commit
	// idLength maps a repository's root to the length of its commit ids: 40 for SHA-1 objects and 64
	// for SHA-256 ones.
	idLength map[string]int
	// worktrees maps a linked worktree's root to its repository's.
	worktrees map[string]string
	// own maps a linked worktree's root to the revisions it reads differently from its repository,
	// such as HEAD and what is relative to it.
	own map[string]map[string]core.Commit
}

var _ Revisions = (*Fake)(nil)

// sha1IDLength is the length of a commit id in a repository of SHA-1 objects, git's default.
const sha1IDLength = 40

// NewFake returns a Fake with no repository.
func NewFake() *Fake {
	return &Fake{repos: map[string]map[string]core.Commit{}, idLength: map[string]int{}, worktrees: map[string]string{}, own: map[string]map[string]core.Commit{}}
}

// AddRepo makes a repository at the absolute path, whose revisions are the given names for
// commits. The commits are of one object format, as a repository's are: all 40 digits (SHA-1, and
// a repository with no commit) or all 64 (SHA-256). A full commit of that length always names
// itself, and a shorter string of digits is an abbreviation, as git reads them.
func (f *Fake) AddRepo(path string, revisions map[string]core.Commit) {
	f.mu.Lock()
	defer f.mu.Unlock()
	length := 0
	for name, c := range revisions {
		if !c.Valid() || (length != 0 && len(c) != length) {
			panic(fmt.Sprintf("gitrepo.Fake: revision %q of %s names %q, which is not a full commit id of the repository's one object format", name, path, c))
		}
		length = len(c)
	}
	if length == 0 {
		length = sha1IDLength
	}
	f.repos[filepath.Clean(path)] = revisions
	f.idLength[filepath.Clean(path)] = length
}

// AddWorktree makes path a linked worktree of the repository at repo, which must have been added.
// It reads the repository's revisions, as a linked worktree shares its branches and commits, except
// those in own, which it reads as its own, as git reads HEAD and HEAD~1 in each worktree. own may
// be nil.
func (f *Fake) AddWorktree(path, repo string, own map[string]core.Commit) {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.worktrees[filepath.Clean(path)] = filepath.Clean(repo)
	f.own[filepath.Clean(path)] = own
}

// repoOf returns the repository that contains dir, through a worktree when dir is in one, and the
// root of the work tree that contains dir.
func (f *Fake) repoOf(dir string) (repo, workTree string, ok bool) {
	for d := filepath.Clean(dir); ; d = filepath.Dir(d) {
		if _, ok := f.repos[d]; ok {
			return d, d, true
		}
		if repo, ok := f.worktrees[d]; ok {
			_, known := f.repos[repo]
			return repo, d, known
		}
		if d == filepath.Dir(d) {
			return "", "", false
		}
	}
}

// Resolve implements Resolver: the repository whose root, or whose linked worktree's root, is dir
// or a parent of it.
func (f *Fake) Resolve(_ context.Context, dir string) (core.Repository, error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	if filepath.IsAbs(dir) {
		if repo, _, ok := f.repoOf(dir); ok {
			return core.Repository(repo), nil
		}
	}
	return "", &core.Failure{Kind: core.FailureInvalidInput, Message: fmt.Sprintf("context.repository: %s is not in a git repository", dir)}
}

// Commit implements Git.
func (f *Fake) Commit(_ context.Context, dir, revision string) (core.Commit, error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	repository, workTree, ok := f.repoOf(dir)
	if !ok {
		return "", &core.Failure{Kind: core.FailureNotFound, Message: fmt.Sprintf("%s is not in a repository", dir)}
	}
	if c, ok := f.own[workTree][revision]; ok {
		return c, nil
	}
	revs := f.repos[repository]
	if c, ok := revs[revision]; ok {
		return c, nil
	}
	if c := core.Commit(revision); c.Valid() && len(c) == f.idLength[repository] {
		return c, nil
	}
	// An abbreviated hash names the one commit it starts.
	var found core.Commit
	for _, c := range revs {
		if len(revision) >= 4 && strings.HasPrefix(string(c), revision) {
			if found != "" && found != c {
				return "", &core.Failure{Kind: core.FailureInvalidInput, Message: fmt.Sprintf("commit: %q is ambiguous", revision)}
			}
			found = c
		}
	}
	if found == "" {
		return "", &core.Failure{Kind: core.FailureNotFound, Message: fmt.Sprintf("commit: %q is not a commit of %s", revision, repository)}
	}
	return found, nil
}
