# Building a flow for a user from TARS.ai

TARS.ai's backend can build a flow in a pwc_tars user's Workflow account from a text spec, and publish it as a tool.
The scenario designer in TARS.ai uses this when a customer's scenario needs fixed steps, a schedule, or a connector
that an agent alone cannot provide.

## Routes

All three routes are under `/api/v1/tars/builder` and accept only TARS.ai's service token (HS256, audience
`langflow-service`, signed with `TARS_LANGFLOW_SSO_SECRET`). The caller names the user as `tars_id`.

| Route | What it does |
| --- | --- |
| `POST /flows` | Builds a new flow from `spec`. Returns 201 with the flow. |
| `PUT /flows/{flow_id}` | Replaces a flow the user may edit with what `spec` defines. The flow id is kept. |
| `POST /components/describe` | Returns the inputs, outputs, and fields of up to 20 component types. |

Request body for the two flow routes:

| Field | Meaning |
| --- | --- |
| `tars_id` | The pwc_tars user. The flow is saved in this user's account. |
| `spec` | The flow, in the text format the flow-builder tools take (`name`, `nodes`, `edges`, `config`). |
| `project_id` | A project of that user. Their default project when omitted. |
| `tool_name` | Publishes the flow as a tool under this name. Must match `^[a-z][a-z0-9_]{2,63}$`. Left unpublished when omitted. |
| `tool_description` | The tool's description. |
| `validate_flow` | Builds the flow once to check it. Off by default. |

The response gives `flow_id`, `name`, `project_id`, `published`, `tool_name`, `node_count`, `edge_count`, and
`triggers` (each with `id`, `name`, `kind`, `state`).

## How a build runs

The service token carries no user, so the route does not build with it. It finds the Langflow account linked to
`tars_id`, mints an access token of that account that lives two minutes, and binds the flow-builder tools
(`lfx.mcp.server`) to a loopback client that carries it. This is the same loopback the MCP mount at
`/api/v1/agentic/mcp` uses. Every step is an ordinary REST call of that user:

- The component list is the one that user sees, including extension components such as
  `ext:tars:TarsToolComponent@extra` and `ext:microsoft:OutlookSendComponent@official`. A spec must use these full
  keys for extension components.
- Fields a component adds when another field is set, such as the argument fields of a TARS Tool, are created the way
  the canvas creates them.
- Projects and existing flows are subject to that user's authorization, including shares.

The token stays in the process and is not returned.

## Rules

- The user must have opened Workflow once. Without a linked account the route answers 409 `account_missing`, and 409
  `account_inactive` for a deactivated one. These are 409 rather than 404 because Langflow rewrites the body of every
  404 under `/api` when the frontend is served.
- A spec that cannot be built answers 400 `build_failed` with the builder's message, and a flow the build created is
  removed. A flow that `PUT` only replaced is kept.
- Naming a project the user cannot build in answers 400 `project_unavailable`. Langflow would otherwise save into the
  user's default project without saying so.
- `validate_flow` runs the flow's components. It can spend model tokens and do whatever the components do, such as
  sending mail.
- Triggers are reported and left as saved. A schedule trigger is created in the `pending` state. Arming a flow to run
  unattended stays with the user, in Workflow.

## Naming a model

A spec sets the model of a Language Model or Agent node in its `config` section, in one of two forms:

```text
config:
  B.model: gpt-5.4-mini
  C.model: [{"provider": "TARS", "name": "claude-sonnet-4-6"}]
```

- A name alone selects that model from a provider the user is offered. When Langflow's catalog lists the name under a
  provider the user is not offered, such as OpenAI while language models are limited to TARS, the offered provider is
  used instead.
- The list form names the provider as well, and only that provider is accepted.

The flow is saved with the same value the canvas stores when a user picks the model.

The build answers 400 `build_failed`, and a new flow is removed, when the model cannot be used as named:

- The name is unknown or misspelled. The message lists the models the node offers.
- The model belongs to a provider the user is not offered.
- pwc_tars cannot be reached, so no TARS model is offered.

A node whose model the spec leaves out is saved without a model, so a spec names the model of every such node.

## Publishing

`tool_name` sets `mcp_enabled` and the tool's action name. TARS.ai then lists the flow as a tool of the server
`workflow_<first 8 hex of the project id>`, with the key `<tool_name>_mcp_workflow_<8 hex>`. The name must be ASCII
because the MCP layer strips other characters from tool names.

## Not covered

- Creating the Langflow account for a user who has never opened Workflow.
- Arming triggers, and connections such as a Microsoft 365 sign-in. Both need the user.
