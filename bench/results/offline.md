# Offline handoff benchmark

Scripted conversations through Relay's real code path with the fake adapter (`python -m bench.offline`). Tokens are estimated as characters / 4. The full transcript is Relay's own rendering of every turn (tool calls as one line, no tool output), so a pasted chat would be larger.

## Handing a conversation to the other agent

| Turns | Full transcript | First + last 3 turns | Relay | Relay vs full |
|---:|---:|---:|---:|---:|
| 10 | 1,732 | 680 | 976 | 44% smaller |
| 40 | 6,843 | 680 | 2,245 | 67% smaller |
| 100 | 17,062 | 680 | 4,783 | 72% smaller |

## Planted facts each handoff kept

| Turns | Fact | full transcript | first + last 3 turns | Relay |
|---:|---|---|---|---|
| 10 | original request | yes | yes | yes |
| 10 | rule (pinned in Relay) | yes | **no** | yes |
| 10 | constraint said once | yes | **no** | yes |
| 10 | test still failing | yes | yes | yes |
| 10 | file edited mid-way | yes | **no** | yes |
| 40 | original request | yes | yes | yes |
| 40 | rule (pinned in Relay) | yes | **no** | yes |
| 40 | constraint said once | yes | **no** | yes |
| 40 | test still failing | yes | yes | yes |
| 40 | file edited mid-way | yes | **no** | yes |
| 100 | original request | yes | yes | yes |
| 100 | rule (pinned in Relay) | yes | **no** | yes |
| 100 | constraint said once | yes | **no** | yes |
| 100 | test still failing | yes | yes | yes |
| 100 | file edited mid-way | yes | **no** | yes |

The rule is a normal prompt in every handoff; in Relay it was also pinned with `/pin`, as a Relay user would.

## Returning to the first agent after the other changed one file

| Turns | Re-read every seen file | Relay catch-up (with diffs) |
|---:|---:|---:|
| 10 | 6,161 | 307 |
| 40 | 6,161 | 307 |
| 100 | 6,161 | 307 |
