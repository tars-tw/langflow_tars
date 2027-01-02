# Which pwc_tars user a flow run acts as

TARS components (TARS Agent, TARS Tool) reach pwc_tars as one pwc_tars user, and pwc_tars scopes knowledge bases and
databases to that user. The components read the user from the run's request variable `TARS_USER_ID`. This note says
where that value comes from for each kind of run, and who is allowed to set it.

## Where the user comes from

| Run | pwc_tars user |
| --- | --- |
| TARS.ai Workflow tool call, or a flow pwc_tars's own chat starts | The user who is chatting, named in the `x-langflow-global-var-tars_user_id` header on the system account's key |
| Canvas or Playground | The operator the actor cookie names (see `services/tars/actor.py`) |
| Schedule trigger, inbound webhook trigger, or any other trigger | The pwc_tars user linked to the account the run executes as, which is the flow's owner |
| `/api/v1/run`, `/api/v2/workflows`, the OpenAI-compatible route, or a project MCP server, on any other credential | None, unless the caller names their own linked pwc_tars user |

## Triggered runs

A triggered run has no caller, so nobody names a user. Before this change, the TARS components of such a run sent no
user and pwc_tars refused every knowledge base and database call with `user_required`.

A triggered run now acts as its owner. When a graph is built for a run of the `trigger_push` or `trigger_listener`
execution family, `apply_trigger_owner` (`services/tars/identity.py`) sets `TARS_USER_ID` to the pwc_tars user linked
to the executing account. The link is the `sso_user_profile` row that the first TARS sign-in writes.

- The run reaches exactly what the owner reaches in pwc_tars at the time it runs. pwc_tars still checks that the user
  is active, so disabling the owner stops their scheduled flows from reading data.
- An account with no link gets no user. This includes the system account, so a triggered flow in a shared project
  still cannot use knowledge bases or databases.
- A value the run already carries is never replaced.

## Who may name a user

`TARS_USER_ID` and the other `TARS_*` request variables (`TARS_ACCESS_MODE`, `TARS_MESSAGE_ID`, `TARS_DOMAIN_ID`) are
claims. Only the system account's key may make them for someone else. TARS.ai and pwc_tars both call with that key.

For every other caller, `trusted_request_variables` removes the `TARS_*` variables, whether they arrive as
`x-langflow-global-var-*` headers, in the `context.request_variables` of a v1 run request body, or in the `globals` of
a v2 workflow request. One exception keeps
existing scripts working: a `TARS_USER_ID` equal to the caller's own linked pwc_tars user is kept. Variables with other
names are not touched. A dropped variable is logged as a warning.

The filter runs on these entry points:

- `POST /api/v1/run/{flow_id}` and its session-authenticated twin
- `POST /api/v2/workflows` in `sync` mode, the only mode that reads `globals`
- The OpenAI-compatible responses route
- Project MCP servers, on connect and on every message

The `/api/v1/tars/` MCP routes already refuse any key but the system account's, so they are unchanged.

## Deployment check

pwc_tars starts flows with the key in its `KEY_LANGFLOW_API_KEY` setting. That key must belong to the Langflow system
account (`LANGFLOW_SUPERUSER`, with no pwc_tars user linked). If it belongs to another account, the user pwc_tars names
is dropped and the flow's TARS components are refused. Look for the warning
`Dropped pwc_tars request variables` in the Langflow log.
