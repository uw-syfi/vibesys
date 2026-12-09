package core

// JobID names one job. The daemon assigns it when it queues the job.
type JobID string

// Commit is a full commit id, the name git gives a commit in full: 40 hexadecimal characters in a
// repository of SHA-1 objects, and 64 in a repository of SHA-256 objects. Callers resolve refs and
// abbreviations before a Commit exists, so a Commit always names the exact tree a result came from.
//
// A repository has one object format, so the commits of a repository have one length, and so do
// the commits of each of its stores. Which length that is, is the repository's to say: a 40-digit
// id given for a repository of SHA-256 objects is an abbreviation there, and gitwork refuses it as
// not a commit of the repository, as it refuses a 64-digit id in a repository of SHA-1 objects.
type Commit string

// The lengths of a full commit id in git's two object formats.
const (
	sha1CommitLength   = 40
	sha256CommitLength = 64
)

// CommitForm says what a full commit id is, for a message that refuses something else.
const CommitForm = "a full commit id: 40 lowercase hexadecimal digits, or 64 in a repository of SHA-256 objects"

// Valid reports whether the commit is a full commit id of either object format: 40 or 64
// lowercase hexadecimal characters. Two spellings of one commit would be two cache keys, so a
// Commit is lowercase before it is used.
func (c Commit) Valid() bool {
	if len(c) != sha1CommitLength && len(c) != sha256CommitLength {
		return false
	}
	for _, r := range c {
		if (r < '0' || r > '9') && (r < 'a' || r > 'f') {
			return false
		}
	}
	return true
}

// Check returns nil for a valid commit, and otherwise a *Failure of kind FailureInvalidInput that
// names the field and says what a full commit id is. Every refusal of a commit that is not one is
// this one, so the rule and its wording live here alone.
func (c Commit) Check(field string) error {
	if c.Valid() {
		return nil
	}
	return failf(FailureInvalidInput, "%s: %q is not %s", field, c, CommitForm)
}

// JobKey is the cache key of a job: a digest of KeyInputs. Command jobs have none.
type JobKey string

// RunID names one optimization run, the span events and a worktree set belong to.
type RunID string

// PlanNumber is a plan's number, assigned by the store. Zero means no plan.
type PlanNumber uint32

// WorkstreamNumber is a workstream's number, assigned by the store. Zero means no workstream.
type WorkstreamNumber uint32

// CallContext identifies who made a call and about what, once the daemon resolved what the caller
// sent. It fills the envelope of the event the call appends.
type CallContext struct {
	// Scope is the store the call is about: the task, in the repository the caller's directory
	// belongs to.
	Scope Scope
	Run   RunID
	// Harness is the agent harness, such as "claude-code".
	Harness string
	Agent   string
}
