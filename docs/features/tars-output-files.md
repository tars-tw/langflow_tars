# Returning generated files to the chat

A flow can hand the files it produces back with its reply. The Playground shows them on the message, and a TARS.ai
Workflow tool call saves them as attachments of the reply.

## How a file gets back

1. A component puts the file in the run's outbox:
   - **File System**, with **Attach Files to Reply** on: files written by `write_file`, and any file passed to
     `attach_file`. Code files are skipped by `write_file` unless **Skip Code Files When Auto-attaching** is off.
   - **Write File**, with **Attach Files to Reply** on and **Local** storage.
   - A custom component, by calling `add_output_file` from `lfx.base.tars.outputs`.
2. **Chat Output** publishes the outbox when **Return Generated Files** is on (the default), together with any file
   connected to its **Files** input.
3. For a Workflow tool call:
   - **Out-of-band link mode (default with TARS.ai sending `x-tars-output-file-ref: 1`)**: the TARS MCP server returns
     each published file as a lightweight `resource_link` marked `tars/attachment`, with a short-lived (10-minute)
     HMAC-signed relative path in `_meta["tars/workflowFile"]`. TARS.ai streams the file directly from
     `GET /api/v1/tars/output-files/{flow_id}/{file_name}` using the system account's `x-api-key`, avoiding SSE
     single-line size limits and base64 expansion.
   - **Inline fallback (older TARS.ai or generic MCP clients without the header)**: the server returns each file as a
     base64 `EmbeddedResource` marked `tars/attachment`, capped at 3.5 MB total so the SSE line stays under TARS.ai's
     5 MB limit.

**Attach Files to Reply** is off by default, so a flow returns no files until it is turned on. A flow saved before this
feature must have its Chat Output component updated first.

## Limits

| Variable | Default | Effect |
| --- | --- | --- |
| `TARS_OUTPUT_FILE_MAX_BYTES` | `52428800` (50 MB) | Largest single file a run can return. |
| `TARS_OUTPUT_FILE_MAX_COUNT` | `20` | Most files one run can return. |
| `TARS_OUTPUT_FILES_MAX_TOTAL_BYTES` | `104857600` (100 MB in link mode) / `3670016` (3.5 MB in inline fallback) | Most file bytes in one reply to TARS.ai. Does not apply to the Playground. |
| `TARS_OUTPUT_FILE_TTL_SECONDS` | `86400` (24 hours) | Age after which a published file can be removed. Removal happens the next time the same flow returns files. |

A value that is not a positive integer is ignored and the default applies.

A file over the per-file or total limit is not sent to TARS.ai; the reply says so in text instead.

### Alignment with TARS.ai

In out-of-band link mode, file bytes never enter the MCP SSE stream. TARS.ai enforces its own per-file and per-call
download limits via `tars.mcpFiles.maxBytes` (default 50 MB) and `tars.mcpFiles.maxTotalBytes` (default 100 MB) in
`librechat.yaml`.

For older TARS.ai instances using inline fallback, the MCP reply is a single SSE line with base64 encoding (+33%).
Raising `TARS_OUTPUT_FILES_MAX_TOTAL_BYTES` in inline mode also requires raising TARS.ai's
`MCP_STREAMABLE_HTTP_MAX_LINE_BYTES` (within `MCP_STREAMABLE_HTTP_MAX_RESPONSE_BYTES`).

## Limitations

- Files are returned only with local storage, not S3.
- The first Chat Output to run takes every file produced so far, including one inside a Loop.
- Files produced inside a flow called with **Run Flow** are not returned by the calling flow.
- When a run pauses for human input, files produced before the pause are not returned after it resumes.
