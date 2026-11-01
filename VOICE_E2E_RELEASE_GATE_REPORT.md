# Call-E — Voice Service End-to-End Reliability: Release Gate Report

## 1. Verdict

**DEMO READY WITH LIMITATIONS.**

The voice path is code-complete, statically verified, and runtime-healthy, and the
diagnostics dashboard now reports call/turn outcomes accurately. However, definitive
acceptance of the spoken end-to-end experience (greeting audible, caller audio
transcribed in a live session, long response played without truncation, genuine
barge-in, second-call isolation under a real RTP session) requires a human-operated
SIP call that was **not placed** in this session. Those items are marked **NOT
VERIFIED** below, not PASS. The reliability defects that previously produced silence,
lost provider errors, contradictory dashboard wording, and orphaned tasks are fixed
and covered by tests, but a mocked suite is not evidence of a live call.

## 2. Root causes confirmed (symptom → actual cause → evidence)

| Symptom | Actual cause | Evidence |
|---|---|---|
| `RuntimeError: Runtime stream error: {}` | A bare, non-JSON SSE error frame was tolerantly parsed into an empty object, discarding the provider error. | `stream_errors.py` docstring + `_describe_stream_error` (agent_runtime.py:66) now reconstruct `error=… message=… status=… retryable=…`; covered by `test_stream_errors.py`, `test_live_health`/runtime tests. |
| Dashboard said "no live call exercised" while failure events existed | `recent_call` used a single success/failure counter and could not distinguish before-connect vs after-connect failure. | Rewritten as a five-state classifier (checks.py:728); unit tests `test_recent_call_*` (9) assert each outcome; live run shows honest `not_tested` + all-zero evidence counts when no call ran. |
| A healthy long streamed answer risked a `voice_turn_timeout` cutoff | A wall-clock turn deadline counted normal 20 ms-paced RTP playback as inactivity. | Deadline reschedules on every streamed frame (service.py:440 `_stream_frame` → `cm.reschedule`); tests at `test_telephony_service.py:1138` (survives) and `:1170` (stall still fails fast). |
| ARI liveness check always FAILed | Probe used `/ari/status`, which does not exist (404). | Switched to `/ari/asterisk/info`; live run: `asterisk_ari pass — ARI /ari/asterisk/info returned 200`. |
| `agent_tenant_resolution` read as DEGRADED "0 agents" | The tenant **list** route binds to the caller principal (`service:internal`), so a service caller always saw 0. | Check now hits the per-turn hop `GET /api/v1/agents/{id}?tenant_id=`; live run: `pass — 'kaari-sales-agent' resolves for this tenant (status=active)`. |
| `docker compose … asterisk` → "no such service: asterisk" | Asterisk is defined only in the overlay `docker-compose.asterisk.yml`; the base file has 13 services. Documentation implied it was an orphan. | Container label `call-e/asterisk` confirms it belongs to the loaded project. Runbook §0 documents the two-file invocation; the check's suggested_action uses the explicit `-f -f` form. |
| "Task exception was never retrieved" | The filler-race `__anext__` task was orphaned on timeout/cancel. | `finally` cancels + drains `pending` and suppresses cleanup errors (session.py:1101). |

## 3. Files changed (this session) and why

- [services/voice-service/src/voice_service/live_health/checks.py](file:///C:/Users/darsh/OneDrive/Desktop/Call-E/Call-E/services/voice-service/src/voice_service/live_health/checks.py) — `_check_recent_call` replaced with the five-state outcome classifier (Phase 4); `_check_dev_phone_registered` suggested_action corrected to the two-file Compose form (Phase 1).
- [services/voice-service/tests/test_live_health.py](file:///C:/Users/darsh/OneDrive/Desktop/Call-E/Call-E/services/voice-service/tests/test_live_health.py) — added 9 regression tests covering each recent_call state, the "never say 'not exercised' when events exist" rule, cross-tenant scoping, and evidence counts.
- [DEMO_RUNBOOK.md](file:///C:/Users/darsh/OneDrive/Desktop/Call-E/Call-E/DEMO_RUNBOOK.md) — §0 Compose-invocation section (two-file reality, `COMPOSE_FILE` separator caveat on Windows, explicit `-f -f`) and removal of the stale orphan claim.

Phase 2/3/5/6 areas were inspected and found already implemented and test-covered (inactivity watchdog, sustained-speech barge-in gating, structured SSE errors, safe error propagation, task draining, knowledge `KnowledgeUnavailableError` never flattened, no-guess system prompt). No further code defects were found that warranted a change; the smallest coherent change set above is the delta.

## 4. Verification (exact commands + results)

```
uv run pytest services/voice-service/tests      --import-mode=importlib   → 397 passed
uv run pytest services/agent-service/tests      --import-mode=importlib   → 237 passed
uv run pytest services/knowledge-service/tests  --import-mode=importlib   → 162 passed
uv run pytest shared/tests                      --import-mode=importlib   → 16 passed
uv run pytest services/auth-service/tests services/api-gateway/tests      → 15 passed
frontend: node --test "tests/*.test.ts"                                   → 21 passed
frontend: npx tsc --noEmit                                                → exit 0
frontend: npx eslint . --ext .ts,.tsx                                     → exit 0
frontend: npx next build                                                  → exit 0 (/diagnostics prerendered ○)
docker compose -f docker-compose.yml -f docker-compose.asterisk.yml build voice-service  → exit 0
docker compose … up -d voice-service                                      → recreated, healthy
```
Total automated: **848 passing**, 0 failures.

Live diagnostics run (inside container, service token from env, never printed;
`GET /api/v1/diagnostics/health?tenant_id=kaari-planters`):
`summary = passed 8 / failed 0 / degraded 0 / not_tested 5`, first_failure null.
`recent_call` → `not_tested`, evidence `answered=0 created=0 setup_failed=0
call_failed=0 turn_failed=0 turn_ok=0 window=30m`.

## 5. Runtime state (no secrets)

- Compose project `call-e`; **14 containers healthy** (traefik = Up, no healthcheck). voice-service Up 8 min (freshly recreated); all others Up 4–6 h. Asterisk container labels = project `call-e`, service `asterisk`, healthy — confirming it belongs to the loaded two-file configuration.
- ARI `/ari/asterisk/info` = 200. Agent-service `/health` = 200. Knowledge `/ready` green; embedding provider live: `nomic-embed-text`, 768 dims. Catalog retrieval: **3 grounded chunks**.
- Inbound agent `kaari-sales-agent` resolves for tenant `kaari-planters` (status=active) via the tenant-scoped hop.
- PJSIP: one `dev-phone` contact present, status **NonQual** (registered in the AOR but pending re-qualify). The softphone must be brought on-line/re-registered before a live call.
- Not exercised by me: a real SIP call (needs a human at the softphone + Windows microphone ON — the documented DAY12 caller-audio root cause).

## 6. Release acceptance checklist

| # | Item | Status | Evidence |
|---|---|---|---|
| 1 | Compose config vs runtime reconciled | PASS | 14 healthy; asterisk label `call-e/asterisk`; runbook §0 documents two-file invocation |
| 2 | SIP registration + call admission | PARTIAL / NOT VERIFIED | dev-phone contact exists (NonQual); live admission pending a real call |
| 3 | Answer + greeting audible | NOT VERIFIED | needs human call |
| 4 | Caller audio reaches STT | NOT VERIFIED | needs call + Windows mic ON (DAY12) |
| 5 | Final transcript → correct tenant-bound agent | PASS (config) / call NOT VERIFIED | agent resolves active for kaari-planters; live hop pending |
| 6 | Grounded catalog retrieval | PASS | diagnostics: 3 grounded chunks |
| 7 | LLM stream complete or correctly-handled error | PASS (code+tests) / live NOT VERIFIED | structured SSE error handling; agent 237 pass |
| 8 | TTS audio reaches caller | NOT VERIFIED | needs human call |
| 9 | Long response without watchdog truncation | PASS (code+tests) / live NOT VERIFIED | inactivity deadline rescheduled per frame; telephony tests |
| 10 | Genuine barge-in without echo self-interrupt | PASS (code+tests) / live NOT VERIFIED | sustained-speech gating tests ignore single-frame echo |
| 11 | Provider/RAG failure → safe no-invented answer | PASS (code+tests) | KnowledgeUnavailableError never flattened; no-guess prompt |
| 12 | Hangup cleans resources; next call starts clean | PASS (code+tests) / live NOT VERIFIED | per-turn fresh abort flag + task drain |
| 13 | Auth + tenant isolation intact | PASS | shared 16 + auth 15 + diagnostics isolation tests; live 401/null/[] |
| 14 | Diagnostics report actual call/turn outcomes | PASS | five-state recent_call; live 8/0/0/5 with honest wording |
| 15 | Tests, lint, typecheck, build pass | PASS | 848 tests; tsc/eslint/build exit 0 |

## 7. Git review (do NOT auto-commit)

- Branch `main`, ahead of `origin/main` by 10 commits, plus 65 modified + 51 untracked
  files accumulated across prior sessions.
- This session's delta is small and focused (3 files, section 3). Everything else in
  the tree is prior legitimate work — do not reset/clean/discard.
- **Inspect before committing:** `conversation-errors.txt` and the `DAY11_monitor_logs/`
  directory are captured logs; verify no tokens, keys, SIP passwords, or caller phone
  numbers before adding them. Prefer keeping raw captures out of the repo.
- Untracked report `.md` files are prior deliverables; the live_health dashboard,
  stream_errors, diagnostics frontend, and their tests should be committed together
  as the reliability feature.

## 8. Next action

Single highest-priority action: **place one human-operated SIP call** to convert
items 2–5/7–10/12 from NOT VERIFIED to PASS/FAIL. Prerequisites: host Ollama up
(already live), softphone re-registered to move `dev-phone` from NonQual to an active
contact, and **Windows System → Sound → Input + Privacy → Microphone ON** (the DAY12
caller-audio root cause). Watch the dashboard at `/diagnostics` during the call;
`recent_call` should transition through the connect states to PASS with non-zero
`turn_ok`.

If/when that acceptance call passes, review and commit with:

```bash
cd "C:/Users/darsh/OneDrive/Desktop/Call-E/Call-E"
git status --short                                  # review everything first
# sanity-scan captures for secrets before ever staging them:
git add services/voice-service/src/voice_service/live_health/checks.py \
        services/voice-service/tests/test_live_health.py \
        DEMO_RUNBOOK.md
git diff --cached --stat
git commit -m "fix(voice): five-state recent-call diagnostics + two-file compose docs"
git push origin main
```

Stage the broader dashboard/stream-frontend work as its own reviewed commit;
do not `git add -A` until `conversation-errors.txt` and the log directory are
confirmed secret-free.
