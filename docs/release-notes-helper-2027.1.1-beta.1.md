# Ceviz Helper 2027.1.1 Beta 1

Tag: `ceviz-helper-v2027.1.1-beta.1`.
Compatible app: **Ceviz 2026.6.5** on iPhone and Apple Watch, current TestFlight build
**1798780356**. This is a helper-source release; no app update is needed for it.

## Included behavior

- **A stopped Gateway is named.** When OpenClaw's Gateway is down or its configuration is
  invalid, the Watch now says so and that the command did not run. The job is marked blocked
  and its next step is to fix the Gateway and send the command again. Before, it showed a
  generic failure code.
- **A routed command keeps the conversation.** When a router plugin sends a command to another
  model, that turn runs in a separate session and could not see earlier messages. The helper
  now adds the recent conversation to such turns only: at most five jobs from the last two
  hours, with the latest report shortened and secrets masked. Turns on the agent's own model
  already see their history and are unchanged.
- **Credentials stay off answer buttons.** If a suggested answer mentions a password, token or
  API key, the helper drops all buttons for that question; the user can still answer freely.
  The agent is also told not to ask for credentials.
- **Configuration edits are checked.** The agent is told to back up an OpenClaw configuration
  file first, use documented keys only, run `openclaw config validate` afterwards and restore
  the backup if that fails. This is an instruction to the agent, not an enforced limit.
- **Cleaner fallback summaries.** Leftover report markers and Markdown signs no longer reach
  the Watch when the agent does not answer in the expected format.
- **A finished job keeps its duration.** The elapsed time of a finished job grew every time the
  job was read, so an old report could show days. Durations already stored too high are not
  corrected.

Everything in [2026.10.24 Beta 1](release-notes-helper-2026.10.24-beta.1.md) is included.

## Installation and safety

New installations follow the [new-installation guide](../README.md#install-the-backend). Existing
users follow the [update and recovery guide](../deploy/README.md#update-existing-installation) with
the updater downloaded from this tag. The updater and the Python dependencies are unchanged
since 2026.10.24 Beta 1, so the automatic update path applies.

## Validation

- Helper contracts: 362 Python tests, 12 of them new; 15 Windows-only tests are skipped on
  Linux and run in CI on Windows.
- The Gateway message was checked against the log of a real outage, and a real routed turn on
  Claude Sonnet answered from the added conversation.
