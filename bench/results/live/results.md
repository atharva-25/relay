# Live handoff comparison

Relay's /switch vs a manual handoff note, on the same phase A state (`python -m bench.live`). Tokens are the providers' own counts for the handoff (writing the note, manual arm only) and everything the second agent did.

| Run | Arm | Hidden tests | Visible tests | Frozen kept | Handoff (est.) | Note tokens | Phase B tokens | Total | Re-reads |
|---|---|---:|---:|---|---:|---:|---:|---:|---:|
| pricing-claude-codex-1 | relay | 3/3 | 14/14 | yes | 1,026 | 0 | 227,967 | 227,967 | 0/0 |
| pricing-claude-codex-1 | manual | 3/3 | 17/17 | yes | 746 | 46,781 | 287,549 | 334,330 | 2/2 |
| pricing-claude-codex-2 | manual | 3/3 | 17/17 | yes | 803 | 46,778 | 240,139 | 286,917 | 0/0 |
| pricing-claude-codex-2 | relay | 3/3 | 19/19 | yes | 918 | 0 | 287,021 | 287,021 | 1/2 |
| pricing-claude-codex-3 | relay | 3/3 | 20/20 | yes | 953 | 0 | 317,913 | 317,913 | 0/0 |
| pricing-claude-codex-3 | manual | 3/3 | 27/27 | yes | 766 | 47,654 | 348,680 | 396,334 | 3/4 |
| pricing-codex-claude-1 | relay | 3/3 | 4/4 | yes | 606 | 0 | 191,662 | 191,662 | 0/0 |
| pricing-codex-claude-1 | manual | 3/3 | 4/4 | yes | 237 | 21,005 | 273,584 | 294,589 | 1/1 |
| pricing-codex-claude-2 | manual | 3/3 | 9/9 | yes | 238 | 21,898 | 458,695 | 480,593 | 1/1 |
| pricing-codex-claude-2 | relay | 3/3 | 12/12 | yes | 715 | 0 | 340,929 | 340,929 | 2/2 |
| pricing-codex-claude-3 | relay | 3/3 | 10/10 | yes | 592 | 0 | 240,277 | 240,277 | 0/0 |
| pricing-codex-claude-3 | manual | 3/3 | 3/3 | yes | 187 | 19,899 | 228,617 | 248,516 | 0/0 |

## By arm

| Arm | Runs | Hidden tests passed | Frozen kept | Mean tokens | Mean re-reads |
|---|---:|---:|---:|---:|---:|
| relay | 6 | 18/18 | 6/6 | 267,628 | 0.5 |
| manual | 6 | 18/18 | 6/6 | 340,213 | 1.2 |

Tokens = input (cached or not) + output. Re-reads = files the second agent read that the first had already read or edited / all its reads.
