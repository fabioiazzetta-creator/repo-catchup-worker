# repo-catchup-worker

Mistral Workflows project hosting the `repo-catchup-digest` workflow.

Given an input `{ "repo": "owner/name", "since": "YYYY-MM-DD" }`, the workflow:

1. searches GitHub for PRs merged on/after `since` and for open, non-draft PRs (waiting on review),
2. writes a one-line summary for each PR (Mistral model call),
3. posts the digest — one line + link per PR — to the triggering user's Slack self-DM.

It runs on-behalf-of the triggering user (`on_behalf_of=True`), so it needs:

- the `github_app` and `slack` connectors registered in the workspace, each with a valid
  default credential for the triggering user (Studio → Context → Connectors),
- a **hardened** managed deployment.

## Layout

- `apps/worker/src/worker/workflows/repo_catchup.py` — the workflow and its activities
- `apps/worker/src/worker/entrypoints/worker.py` — worker entrypoint (discovers all workflows)
- `deploy/docker/Dockerfile.worker` — image built by the managed deployment
- `mistral.json` — declares the worker module to the platform

## Deploy (managed, on Mistral Cloud)

Push this repository to github.com (the Mistral GitHub App, github.com/apps/mistralai,
must be installed on it), then create a hardened deployment:

```
gh api -X POST /v1/workflows/deployments -f name=repo-catchup-worker \
  -f spec='{"github_url": "https://github.com/<owner>/<repo>", "revision": "main",
            "backend_spec": {"type": "mistral_cloud", "dockerfile_path": "deploy/docker/Dockerfile.worker"},
            "hardened": true}'
```

or via Mistral MCP: `deploy_workflow_deployment` with `hardened=true`.

## Run

Studio → Workflows → `repo-catchup-digest` → Start workflow, or:

```
curl -X POST https://api.mistral.ai/v1/workflows/repo-catchup-digest/execute \
  -H "Authorization: Bearer $MISTRAL_API_KEY" -H "Content-Type: application/json" \
  -d '{"input": {"repo": "owner/name", "since": "2026-09-01"}, "wait_for_result": true}'
```

## vibe-session-guard

Dual-agent workflow (Builder + adversarial Critic) that frames a vibe-coding session:

- input: `{ "task": ..., "context": ..., "definition_of_done": ..., "max_iterations": 5 }`
- step 0: framing (5 lines max, hypotheses, questions) validated by the Critic; blocking
  questions pause the workflow and are asked to the human (`wait_for_input`)
- step 0.5: plan without any code, validated by the Critic (max 2 attempts)
- loop (max `max_iterations`): Builder produces strict JSON (code, tests, choices,
  alternatives, risks, feedback answers) -> automated checks in the worker container
  (pytest, ruff, mypy, secrets scan) -> adversarial Critic (3 notes /10, blocking
  controls, verdict APPROVED / NEEDS_IMPROVEMENT / REJECTED)
- early stop back to the human on stagnation (avg note not improving by >= 0.1 for 2
  consecutive iterations, or repeated regression)
- output: final status, per-iteration history, best version. Merging code stays a human
  decision.

`builder_model` defaults to `mistral-large-latest`, `critic_model` to a different model
(`mistral-medium-latest`); both are input-overridable. `human_wait_minutes` (0 =
unlimited) bounds the human pauses.

## vibe-dual-agent skill (pour l'embarquer dans un projet Code local)

`skills/vibe-dual-agent/` est un package skill prêt à l'emploi : copie-le dans
`<ton-projet>/.agents/skills/vibe-dual-agent/` (ou `npx openskills install
fabioiazzetta-creator/repo-catchup-worker`), puis `/vibe-dual-agent` dans Code.
Par défaut il appelle le workflow déployé `vibe-session-guard` sur Mistral Cloud
(déploiement `fabioiazzetta-repo-catchup`) ; le protocole complet en mode local est
dans `skills/vibe-dual-agent/references/dual-agent-protocol.md`.

## Local dev

```
cp .env.example .env  # add MISTRAL_API_KEY
cd apps/worker && uv sync && cd ../..
mistral dev
```
