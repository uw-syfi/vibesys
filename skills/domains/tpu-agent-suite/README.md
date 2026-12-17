# Vendored: Google tpu-agent-suite (TPU kernel and roofline skills)

These skills come from Google's open-source
[`google-pytorch/tpu-agent-suite`](https://github.com/google-pytorch/tpu-agent-suite),
licensed under **Apache-2.0** (see `LICENSE`).

They teach an agent to design, prove and optimize **Pallas / Mosaic** kernels for Google Cloud
TPUs, to find upstream examples of a Pallas pattern, and to model the analytic roofline of an LLM
on TPU. VibeSys surfaces them automatically when running with `--backend tpu`, for both the
`kernel-writing` and `llm-serving` domains (see `.vibesys.toml` and
`docs/contributing/skill-metadata.md`).

## What's vendored

| Skill | Purpose |
| ----- | ------- |
| `write-tpu-kernels` | Design, prove, build, probe and optimize a custom Pallas/Mosaic TPU kernel, or return an evidenced verdict that none is warranted. |
| `code-reference` | Fetch `jax-ml/jax` and `openxla/tokamax` and route a kernel question to the upstream test or op that answers it. |
| `roofline-analysis` | Per-op FLOPs, HBM bytes and collective volume of an LLM on TPU, with stdlib-only scripts (`roofline.py --selftest`). |

Upstream's router (`tpu-agent`), its subagents (`agents/`), its runtime and hooks
(`framework/`), its knowledge base (`data/`), and its job-driven skills (`accuracy-check`,
`close-gaps`, `workload-microbenchmark`, `decompose-optimization`, `change-preflight`, the
review skills and the training skills) are intentionally omitted. They run inside the suite's
own orchestration and compute runtime (Cloud TPU VMs and GKE jobs reached through
`runtime.py compute`), which a VibeSys run replaces: the run already executes on the TPU host,
and the task's benchmark, accuracy checker and judge decide what is accepted.

## Rendered, not copied

Upstream authors skills as templates for its own compiler, so a verbatim copy would leave
`{{...}}` tokens unresolved. `update.sh` therefore runs `render.py` on a pinned checkout, and
that is the only place the vendored files change. For each skill it:

- bundles every reference, script and schema the skill reaches (through its `scripts:` /
  `references:` frontmatter and `{{reference:X}}`, `{{script:X}}`, `{{schema:X}}` tokens,
  transitively) into the skill directory, and rewrites each token to the path relative to the
  file naming it, which is what upstream's absolute install path becomes inside one skill;
- renames reference documents upstream calls `SKILL.md` to `GUIDE.md`, because skill
  discovery treats every `SKILL.md` below a skill root as a skill of its own;
- rewrites `{{skill:X}}` to the skill's name, `{{agent:X}}` to "the suite's `X` subagent",
  and `{{runtime}}`, `{{runs}}`, `{{package}}`, `{{package_tag}}` to `<suite-runtime>`-style
  placeholders;
- keeps only the Agent Skills `name` and `description` frontmatter, shortening a description
  over 1,024 characters by dropping middle sentences (only `write-tpu-kernels` today).

The render fails if any token is left over or a named file is missing.

## First-party: `tpu-safeguards`

`tpu-safeguards/` is **not** vendored. It is a VibeSys skill holding the required-safeguards
checklist for TPU work, which the `optimize` lead copies into implement and combine briefs,
and the key for reading the vendored skills inside a VibeSys run: what `<suite-runtime>
compute ...` and the suite's subagents become when the agent is already on the TPU host. It
sits beside `skills/`, so `./update.sh` leaves it alone, and the sidecar scopes it to `tpu`
like the vendored skills.

## Provenance

- Upstream: https://github.com/google-pytorch/tpu-agent-suite
- Pinned commit: `768609768939f9585cd76e0966e7ac9f2c26523a` (tpu-agent-suite 0.7.0)
- License: Apache-2.0

**Do not hand-edit** the files under `skills/`. Re-vendor with `./update.sh` to pull a newer
upstream revision, and put any new fix-up in `render.py`. The vendored Python is kept as
rendered: `skills/domains` is excluded from Ruff, so do not reformat it.
