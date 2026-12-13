package app_test

import (
	"fmt"
	"strings"
	"testing"

	"github.com/uw-syfi/vibesys/cli/internal/core"
	"github.com/uw-syfi/vibesys/cli/internal/task"
	"github.com/uw-syfi/vibesys/cli/internal/task/tasktest"
)

// A host check and measure record the backend their task declares and reuse their saved results.
func TestHostResultsRecordTheTaskBackend(t *testing.T) {
	for _, backend := range []core.BackendKind{core.BackendMetal, core.BackendCPU, core.BackendCUDA, core.BackendROCm, core.BackendTrainium} {
		t.Run(string(backend), func(t *testing.T) {
			w := newWorld(t)
			tree := tasktest.Scripted("task", passes, scores)
			path := taskDir + task.ManifestName
			manifest := strings.Replace(string(tree[path].Data), `backends = ["cpu"]`, fmt.Sprintf("backends = [%q]", backend), 1)
			tree[path] = task.File{Data: []byte(manifest)}
			w.tasks.Put(string(call.Scope.Repository()), commit, tree)
			a := w.newApp()
			for _, settings := range []core.Settings{core.CheckSettings{}, core.MeasureSettings{Samples: 1}} {
				job, _ := done(t, a, settings, false)
				if job.State != core.JobSucceeded {
					t.Fatal(describe(job))
				}
				if f := job.Environment; f == nil || f.Kind != core.EnvironmentHost || f.Backend != backend {
					t.Errorf("%s job pinned %v, want host/%s", settings.Kind(), f, backend)
				}
				again, disposition := done(t, a, settings, false)
				if disposition != core.SubmitReused || again.ID != job.ID {
					t.Errorf("second %s = %s %s, want %s reused", settings.Kind(), disposition, again.ID, job.ID)
				}
			}
			results := w.results(a)
			if len(results) != 2 {
				t.Fatalf("saved %d results, want 2", len(results))
			}
			for _, r := range results {
				if f := r.Environment; f.Kind != core.EnvironmentHost || f.Backend != backend {
					t.Errorf("%T saved %s/%s, want host/%s", r.Outcome, f.Kind, f.Backend, backend)
				}
			}
		})
	}
}
