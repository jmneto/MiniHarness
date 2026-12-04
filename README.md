# MiniHarness

MiniHarness is a minimalist LLM harness for Windows. It gives a frontier model one tool: `PowerShell`, and
gets out of the way. The model reads files, edits code, searches, and builds by asking for `pwsh` commands, and you
approve each one before it runs. There is no hidden induced behavior control.

The harness does only the bookkeeping. It runs every command in a fresh process with a timeout, saves each step so a
session can be resumed, and keeps a running tally of tokens and cost, all with nothing beyond Python's standard
library.

![MiniHarness right after launch: an empty prompt with the status bar at the bottom](docs/screenshot.png)

## Requirements

- Windows, Python 3.14+, PowerShell 7 (`pwsh`)
- An Azure OpenAI deployment that supports the Responses API
- An Entra ID app registration with the `Cognitive Services OpenAI User` role on that resource:

```powershell
az ad app create --display-name miniharness                     # note appId
az ad sp create --id <appId>
az ad app credential reset --id <appId> --display-name miniharness --years 1   # note password and tenant
az role assignment create --assignee <appId> --role "Cognitive Services OpenAI User" --scope <openai-resource-id>
```

## Setup

Run `python -m miniharness` from the repository folder. The first run creates `.env` from `.env.example` and exits.
Fill in:

| Key | Value |
|---|---|
| `AZURE_TENANT_ID` | `tenant` from `az ad app credential reset` |
| `AZURE_CLIENT_ID` | `appId` |
| `AZURE_CLIENT_SECRET` | `password` |
| `AZURE_OPENAI_ENDPOINT` | `https://<resource>.openai.azure.com/openai/v1` |
| `AZURE_OPENAI_DEPLOYMENT` | the deployment name |

The other keys in `.env.example` are optional.

## Use

```powershell
python -m miniharness
```
- **Working folder:** the first time, the folder you start from. After that, the last folder you used (`/cd` or
  `/resume`).
- **Input:** Enter sends. Ctrl+Enter or a trailing `\` adds a line. Ctrl+C stops a turn. Ctrl+Z quits. Replies stream
  as they arrive.
- **Approval:** `y` yes, `n` no, `a` yes for the rest of this turn.
- **Status bar:** the bottom row shows the model, token usage, cost, session, and approval state.

| Command | Effect |
|---|---|
| `/help`, `/?` | list commands |
| `/cls` | clear the screen |
| `/cd [folder]` | show or change the working folder |
| `/approve [on\|off]` | toggle command approval |
| `/status` | model, folder, settings, session, and usage |
| `/session` | current session details |
| `/sessions [all]` | list sessions |
| `/new`, `/fork`, `/rename` `[name]` | manage the current session |
| `/resume [sessionid]` | continue a session |
| `/delete`, `/prune` | remove sessions |
| `/exit`, `/quit`, `/q` | quit |

Sessions and memory are stored in `%USERPROFILE%\.miniharness` (or `MINIHARNESS_HOME`).

## Security

There is no sandbox. Approved commands run with your permissions and can read `.env`. Use a VM or Windows Sandbox for
untrusted work.
