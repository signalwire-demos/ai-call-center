# Synthetic-caller testing

Automated end-to-end tests that place **real phone calls** at this
deployment's inbound number. The caller is an AI persona ("caller bot") whose
SWML is served by the backend's test harness; after each call the harness
collects the bot's structured verdict, and the runner asserts against backend
ground truth (Call rows, `ai_context`, transcripts, contact memory).

```
testing/
  run_scenario.py                    # runs one scenario
  run_suite.py                       # runs several and reports across them
  scenarios/*.json                   # the phone-call scenarios (22)
  chat/*.yaml                        # text-only triage conversations (see below)
  results/<timestamp>-<scenario>/    # verdicts, reports, assertion output
  .state.json                        # demo-session persistence between runs
```

The scenarios fall into three groups:

- **Scripted regressions** (`fred_returning_caller`, `maria_language_memory`,
  `person_no_department`, `hank_hold_callback`, ...): the caller is told what
  to do, and each one guards a failure a real call found.
- **Flow branches** (`flow_*.json`): one path through triage each, such as
  picking the AI assistant or changing your mind.
- **Naive callers** (`naive_*.json`): the caller is given a situation and no
  script. A hard failure means a caller hit a dead end. A soft failure is a
  friction finding to triage, not a test to make green by coaching the caller.

## One-time setup

1. `.env` (repo root):
   - `TESTING_HARNESS_ENABLED=true`
   - `TEST_CALLER_NUMBER=+1...`: a number **owned by the project** that is
     not the inbound demo number. It is the bot's caller ID; caller memory
     keys off it.
2. Rebuild the backend so the flag takes effect:
   `docker compose up -d --build backend`
3. ngrok running and `EXTERNAL_URL` current.

## Run

```bash
python testing/run_scenario.py testing/scenarios/fred_returning_caller.json

# Several in a row, with one summary across them
python testing/run_suite.py --suite naive
python testing/run_suite.py testing/scenarios/flow_changes_mind.json testing/scenarios/urgent_caller.json
```

`run_suite.py` runs each scenario as its own `run_scenario.py` process, so
every caller gets a fresh workspace and is a first-time caller. `--suite`
picks every scenario whose `_suite` field matches. It exits 1 if any scenario
had a hard failure; soft failures are summarised and never fail the suite.

What happens:

1. Preflight (backend health, harness ping locally and through the tunnel).
2. The previous run's demo workspace is released and a fresh one provisioned
   via `POST /api/demo/start`, so the run exercises real demo onboarding.
3. The test number is paired via the real SMS pairing-code flow; if carrier
   filtering (10DLC) blocks the SMS, the runner injects the same MO payload
   at the signed `sms-inbound` webhook instead.
4. Each mission dials the demo line via the Calling API with the bot
   persona; the runner polls the bot's verdict, then the call-report until
   the awaited artifacts (summary / memory digest / transcript) exist.
5. Assertions print as PASS / FAIL / soft-FAIL; full artifacts land in
   `results/`. Exit code is non-zero on hard failures.

**Caller speech the product never heard?** Check the bot first. The bot
stops talking when it hears the far end, so a line it starts while the
agent is speaking is cut off after a few words, and its transcript still
shows the whole sentence. The runner prints each cut-off ("the bot was cut
off 2x ..."), and the bot's own log is in `run.json` under
`context.verdictN.call_log`: `interrupted`, `barged` and
`text_heard_approx` on its lines say what actually got out. A mission's
`"params": {"enable_barge": false}` makes the bot finish every sentence.

By default the demo workspace is **kept** after a run so you can inspect the
calls in the dashboard; the next run releases it. Pass `--release` to clean
up immediately.

## One run at a time

Only one scenario run may be active against the stack at a time, and no
container restarts while one is in flight. The test number's demo-workspace
binding is exclusive: a concurrent run (or another session's verification)
re-pairs the number and later calls land in the wrong workspace; a mid-run
`docker compose up`/restart of backend or ai-agents breaks whichever call
is on the line. The runner heartbeats its workspace to hold the binding,
but that does not protect against restarts.

## Costs & limits

- Each mission is a real call (per-minute billing) plus one SMS.
- The hosted-demo inbound rate limit is 10 calls/hour per caller number;
  at 2 calls per Fred run that caps you at about 5 runs/hour. Past it a call
  is turned away in a few seconds, no call row is created, and the bot
  reports that no conversation took place.
- Keep `DEBUG_WEBHOOK_ENABLED=false` during suite runs unless you are
  debugging a specific failure; level 2 multiplies tunnel traffic.

## Writing scenarios

A scenario is JSON: `setup`, `missions[]` and `assertions[]`. See the Fred
scenario for the shape.

- `setup.agents[]` creates the people who can answer: a name, their
  languages, the queue they sit in and their status.
- A mission is one call: `persona`, `post_prompt` (the verdict the bot
  reports as JSON), `await` gates (`summary`, `transcript`, `end_reason`, ...)
  and optional `temperature`, `max_call_s` and `params` for the bot.
  `answer_as_agent` has one of the setup agents pick the call up, so a
  scenario can go all the way to a person.
- An assertion has a `target` (a dotted path into `verdictN`, `reportN` or
  `reportN.derived`), an `op`, and a `level` of `hard` (the default) or
  `soft`.

The bot always has one tool, `end_call`; persona text must tell it when to
use it, or the leg idles until `inactivity_timeout`.

| `op` | Passes when |
|---|---|
| `eq` | the value equals the expected one |
| `truthy` | the value is truthy |
| `non_empty` | the value is not empty |
| `contains` | the text contains the expected string |
| `contains_any` | the text contains at least one of the expected strings |
| `not_contains_any` | the text contains none of them |
| `matches` | a case-insensitive regex matches the text |
| `not_matches` | the regex does not match the text |
| `no_unspoken_number` | the AI said no long number the caller had not said first (value: the digit run that counts as long, default 8) |

The three guards (`not_contains_any`, `not_matches`, `no_unspoken_number`)
fail on an empty or missing transcript: nothing examined proves nothing.

## Text-only conversations (`chat/`)

`chat/*.yaml` are triage conversations run as text, with no phone call. They
are written for SignalWire's agent testing tool (an adaptive caller with a
persona and a goal, judged against pass and fail criteria) and point it at
the receptionist through `config_url`. `suite.yaml` lists them.

They are quick and cheap, and cover what the receptionist says and which
tool it calls. They cannot cover the telephony half: queues, the conference,
a person answering, speech recognition, or callers talking over the agent.
Those stay with `run_scenario.py`.
