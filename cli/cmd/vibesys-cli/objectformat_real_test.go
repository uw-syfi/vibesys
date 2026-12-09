package main

import (
	"fmt"
	"strings"
	"testing"

	"google.golang.org/protobuf/encoding/protojson"

	cliv1 "github.com/uw-syfi/vibesys/cli/gen/vibesys/cli/v1"
	"github.com/uw-syfi/vibesys/cli/internal/task"
)

// commitValueTask commits a repository of the object format whose task "bench" checks that the
// checkout holds the committed source and whose benchmark reports the number value.txt holds, with
// a declared noise floor so that two numbers apart compare at three samples.
func (m *machine) commitValueTask(format string) {
	m.t.Helper()
	m.git("init", "-q", "-b", "main", "--object-format="+format)
	m.write("src.txt", "committed\n", 0o644)
	m.write("value.txt", "10\n", 0o644)
	dir := task.TasksDir + "/bench/"
	m.write(dir+task.ManifestName, fmt.Sprintf(`
version = "0.1"
backends = ["cpu"]

[accuracy]
command = ['sh', '-c', 'test "$(cat ${PROJECT_ROOT}/src.txt)" = committed']
timeout_seconds = 60

[benchmark]
command = ['sh', '-c', 'printf x >> %s; printf "{\"ops\": %%s}" "$(cat ${PROJECT_ROOT}/value.txt)" > "$2"', 'sh']
timeout_seconds = 60

[benchmark.result]
json_argument = "--out"
metric = "ops"
`, m.counter), 0o644)
	m.write(dir+task.ObjectiveName, "samples = 3\n\n[[objective]]\nname = \"ops\"\ndirection = \"max\"\nrelative_noise = 0.01\n", 0o644)
	m.git("add", "-A")
	m.git("commit", "-q", "-m", "task")
}

// jobCommits lists the commit of every job `jobs --commit rev` answers, as the daemon sent them.
func (m *machine) jobCommits(rev string) []string {
	m.t.Helper()
	r := m.cli("jobs", "--commit", rev, "--json")
	if r.code != exitOK {
		m.t.Fatalf("jobs --commit %s = %+v", rev, r)
	}
	var listed cliv1.ListJobsResponse
	if err := protojson.Unmarshal([]byte(r.stdout), &listed); err != nil {
		m.t.Fatalf("jobs --commit %s --json: %v\n%s", rev, err, r.stdout)
	}
	var out []string
	for _, j := range listed.GetJobs() {
		out = append(out, j.GetSpec().GetCommit())
	}
	return out
}

// The tool as shipped works the same in a repository of SHA-256 objects, whose commit ids are 64
// digits, as in one of SHA-1 objects: checks and measures of real commits through the daemon, from
// a revision, a branch or an abbreviated id, run in a clean checkout of the commit; a measure is
// answered from the cache; jobs, show and compare find a commit by any of its spellings; a plan links
// jobs; a bound is declared at a commit; and promote moves the result branch. Before, every
// submission in a repository of SHA-256 objects was refused as "not a commit of the repository".
func TestRealARepositoryOfEitherObjectFormatRunsTheSameWay(t *testing.T) {
	t.Parallel()
	for _, format := range []struct {
		name     string
		idLength int
	}{{"sha1", 40}, {"sha256", 64}} {
		t.Run(format.name, func(t *testing.T) {
			t.Parallel()
			m := newMachine(t)
			m.commitValueTask(format.name)
			head := m.git("rev-parse", "HEAD")
			if got := m.git("rev-parse", "--show-object-format"); got != format.name || len(head) != format.idLength {
				t.Fatalf("the repository is of object format %s with commit %s; want %s and %d digits", got, head, format.name, format.idLength)
			}
			m.git("branch", "vibesys/result/bench", head)
			// What is committed is what runs: an edit of the working tree changes nothing.
			m.write("src.txt", "edited after the commit\n", 0o644)

			if r := m.cli("submit", "check", head[:8], "--wait"); r.code != exitOK || !strings.Contains(r.stdout, "succeeded") {
				t.Fatalf("submit check of the abbreviated head = %+v", r)
			}
			m.measured("HEAD", "--samples", "3")
			if m.samples() != 3 {
				t.Fatalf("the head's measure took %d samples, want 3", m.samples())
			}
			// The daemon knows the jobs by the full id, whichever spelling found them.
			for _, rev := range []string{head[:12], head, "main"} {
				if got := m.jobCommits(rev); len(got) != 2 || got[0] != head || got[1] != head {
					t.Errorf("jobs --commit %s = %v, want the check and the measure of %s", rev, got, head)
				}
			}

			// A candidate twice as fast, on a branch of its own, tested by a plan.
			m.git("checkout", "-q", "-b", "faster")
			m.write("value.txt", "20\n", 0o644)
			m.git("commit", "-q", "-m", "faster", "--", "value.txt")
			candidate := m.git("rev-parse", "HEAD")
			plan := m.createPlan("--title", "double the number")
			if ok, _ := m.check(candidate[:10], plan); !ok {
				t.Fatalf("the candidate fails its check")
			}
			m.measured(candidate, "--samples", "3", "--plan", plan)
			if m.samples() != 6 {
				t.Fatalf("%d samples after the candidate's measure, want 6", m.samples())
			}
			if r := m.cli("show", candidate[:12]); r.code != exitOK || !strings.Contains(r.stdout, "20") {
				t.Errorf("show of the abbreviated candidate = %+v, want its measurement", r)
			}
			for _, args := range [][]string{{"compare", candidate}, {"compare", candidate[:9], "--against", head[:9]}} {
				if r := m.cli(args...); r.code != exitOK || !strings.HasPrefix(r.stdout, "better") {
					t.Errorf("%v = %+v, want better", args, r)
				}
			}
			if r := m.cli("plan", "view", plan); r.code != exitOK || !strings.Contains(r.stdout, candidate[:12]) {
				t.Errorf("plan view %s = %+v, want the jobs it links, by commit", plan, r)
			}
			if r := m.cli("bound", "declare", "--objective", "ops", "--value", "100", "--unit", "ops", "--note", "the speed of light", "--commit", candidate[:10]); r.code != exitOK {
				t.Errorf("bound declare at the abbreviated candidate = %+v", r)
			}

			// The candidate is promoted, and the result branch moves to its full id.
			if r := m.cli("promote", candidate[:12]); r.code != exitOK || !strings.HasPrefix(r.stdout, "promoted "+candidate[:12]) {
				t.Fatalf("promote = %+v", r)
			}
			if got := m.git("rev-parse", "vibesys/result/bench"); got != candidate {
				t.Errorf("the result branch is at %s after the promotion, want %s", got, candidate)
			}
			if r := m.cli("result"); r.code != exitOK || !strings.Contains(r.stdout, "head "+candidate[:12]) {
				t.Errorf("result = %+v, want the promoted candidate", r)
			}
			// A measure the cache holds runs nothing.
			if r := m.cli("submit", "measure", candidate, "--samples", "3"); r.code != exitOK || !strings.Contains(r.stdout, "(reused a saved result)") || m.samples() != 6 {
				t.Errorf("a measure the cache holds = %+v, %d samples in all, want 6", r, m.samples())
			}
		})
	}
}
