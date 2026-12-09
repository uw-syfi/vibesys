package storetest

import (
	"reflect"
	"strings"
	"testing"

	"github.com/uw-syfi/vibesys/cli/internal/core"
)

// testCommits holds a store to keeping a commit by its whole id, whichever object format the
// repository has: 40 digits for SHA-1 objects, 64 for SHA-256 ones.
//
// A store belongs to one repository, and a repository has one object format, so the daemon gives a
// store commits of one length. The store itself does not depend on that: it keeps a commit of either
// length whole, and matches a commit only by its whole id. Above all, the first 40 digits of a
// 64-digit commit are a valid commit of the other format and name another commit: a filter for one
// never returns the other's jobs or results, and a submission for one never joins or reuses the
// other's job.
func testCommits(t *testing.T, newStore New) {
	long := core.Commit(strings.Repeat("0123456789abcdef", 4))
	short := long[:40]
	other := core.Commit(strings.Repeat("fedcba9876543210", 4))
	if !long.Valid() || !short.Valid() || !other.Valid() {
		t.Fatalf("the suite's commits %q, %q and %q must be full commit ids", long, short, other)
	}

	t.Run("jobs and results of a 64-digit commit are its own and not its prefix's", func(t *testing.T) {
		e := newEnv(t, newStore)
		jobsOf := map[core.Commit][]core.JobID{}
		for _, c := range []core.Commit{long, short} {
			check := e.savedJob(core.Submission{Spec: core.JobSpec{Commit: c, Settings: core.CheckSettings{}}, Key: keyOfCommit(t, core.JobCheck, c), At: e.now()})
			measure := e.savedJob(core.Submission{Spec: core.JobSpec{Commit: c, Settings: core.MeasureSettings{Samples: 3}}, Key: keyOfCommit(t, core.JobMeasure, c), At: e.now()}, 1, 2, 3)
			jobsOf[c] = []core.JobID{check.ID, measure.ID}
		}
		for _, c := range []core.Commit{long, short} {
			var gotJobs []core.JobID
			for _, j := range e.jobs(core.JobFilter{Commit: c}) {
				if j.Spec.Commit != c {
					t.Errorf("Jobs for %s returned a job of %s", c, j.Spec.Commit)
				}
				gotJobs = append(gotJobs, j.ID)
			}
			if !reflect.DeepEqual(gotJobs, jobsOf[c]) {
				t.Errorf("Jobs for %s = %v, want %v", c, gotJobs, jobsOf[c])
			}
			results := e.results(core.ResultFilter{Commit: c})
			if len(results) != 2 {
				t.Errorf("Results for %s = %d results, want its check and its measurement", c, len(results))
			}
			for _, r := range results {
				if r.Commit != c {
					t.Errorf("Results for %s returned a result of %s", c, r.Commit)
				}
			}
		}
		if got := e.jobs(core.JobFilter{Commit: other}); len(got) != 0 {
			t.Errorf("Jobs for a commit no job ran = %v", got)
		}
	})

	t.Run("a submission for a 64-digit commit reuses its own result and never its prefix's", func(t *testing.T) {
		e := newEnv(t, newStore)
		key := keyOfCommit(t, core.JobCheck, long)
		first := e.savedJob(core.Submission{Spec: core.JobSpec{Commit: long, Settings: core.CheckSettings{}}, Key: key, At: e.now()})
		again := e.submit(core.Submission{Spec: core.JobSpec{Commit: long, Settings: core.CheckSettings{}}, Key: key, At: e.now()})
		if again.Disposition != core.SubmitReused || again.Job.ID != first.ID {
			t.Errorf("the same check of %s again = %s %s, want it to reuse %s", long, again.Disposition, again.Job.ID, first.ID)
		}
		prefix := e.submit(core.Submission{Spec: core.JobSpec{Commit: short, Settings: core.CheckSettings{}}, Key: keyOfCommit(t, core.JobCheck, short), At: e.now()})
		if prefix.Disposition != core.SubmitCreated || prefix.Job.ID == first.ID || prefix.Job.Spec.Commit != short {
			t.Errorf("a check of %s, the first 40 digits of %s, = %s %s of %s; want a new job of its own", short, long, prefix.Disposition, prefix.Job.ID, prefix.Job.Spec.Commit)
		}
	})

	t.Run("promotions and the frontier keep a 64-digit commit whole", func(t *testing.T) {
		e := newEnv(t, newStore)
		p := core.Promotion{
			Commit: long, PreviousHead: other, At: e.now(), ResultJob: core.JobID("j1"),
			Verdict:     core.Verdict{Kind: core.Better, CandidateSamples: 5, BaseSamples: 5, CandidateMean: 1.5, BaseMean: 1.25, Ratio: 1.2, Noise: 0.05},
			Environment: pinned(),
		}
		if err := e.s.RecordPromotion(e.ctx, core.AssumeApproved(p)); err != nil {
			t.Fatal(err)
		}
		if got, err := e.s.Promotions(e.ctx); err != nil || !reflect.DeepEqual(got, []core.Promotion{p}) {
			t.Errorf("Promotions = %+v, %v; want %+v", got, err, p)
		}
		members := []core.FrontierMember{{Commit: long, AddedAt: e.now()}, {Commit: short, AddedAt: e.now()}}
		if _, err := e.s.UpdateFrontier(e.ctx, core.AssumeAdmitted(0, members)); err != nil {
			t.Fatal(err)
		}
		if got, err := e.s.Frontier(e.ctx); err != nil || !reflect.DeepEqual(got.Members, members) {
			t.Errorf("Frontier = %+v, %v; want the members %+v", got, err, members)
		}
	})
}

// keyOfCommit is the key of a job of the kind on the commit, in the suite's environment.
func keyOfCommit(t *testing.T, kind core.JobKind, c core.Commit) core.JobKey {
	t.Helper()
	var settings core.Settings = core.CheckSettings{}
	if kind == core.JobMeasure {
		settings = core.MeasureSettings{}
	}
	key, err := core.NewJobKey(core.KeyInputs{
		Kind: kind, Commit: c, TaskVersion: "v1", Environment: pinned(), Settings: settings, SchemaVersion: core.SchemaVersion,
	})
	if err != nil {
		t.Fatalf("the key of a %s of %s: %v", kind, c, err)
	}
	return key
}
