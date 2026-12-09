# taskreceipt

What your Claude Code tasks cost at API list price, from your own local logs. Reads Codex logs too, in tokens.

![Receipt: 2 months of my Claude Code logs at API list price](receipt.png)

```bash
curl -fsSLO https://raw.githubusercontent.com/AstrowareAI/taskreceipt/main/taskreceipt.py && python3 taskreceipt.py --image
```

That downloads one Python file, prints your totals and saves your own receipt image. Nothing to install. The script never changes your logs and never goes online.

**Run it and post your receipt where you found this, or on X with @xnavkum. I'll repost the most surprising one. If it helped, a star helps others find it.**

## What it showed me

2 months of my Claude Code logs: **$28,268 at API list price**, across 215,472 turns and 13,267 tasks.

- Repeated read-only checks (same call, same result, nothing changed in between): **$26**
- Any repeated call at all, edits and failed calls included: **$504**
- Re-reading the chat from the cache: 51%. Writing it to the cache: 34%. The agent's own output: 15%.
- 2,225 turns came 5+ minutes after the previous turn and wrote the chat to the cache again: $4,686 more than reading the same tokens from the cache.
- Half the total came from 6% of tasks. The priciest single task: $257 over 1,500 turns.

I expected loops. It was re-reading the chat every turn, and a small share of tasks.

## Options

- `--since 2026-10-09 --until 2026-12-09` picks the window (UTC unless you add an offset like `+04:00`). The default is the last 61 days.
- `--image` saves a PNG if Pillow (`pip install pillow`) and a monospace font are found, an SVG otherwise. It never overwrites a file.
- `--sample 20` prints 20 flagged repeats as redacted shapes, to check by hand.
- `--codex-price input,cached_input,output` prices Codex (USD per million tokens); without it, Codex is in tokens.
- It reads `~/.claude/projects` (plus `$CLAUDE_CONFIG_DIR/projects`) and `~/.codex/sessions`. Python 3.9+.

## Next: a hard stop per task

A hard stop for each agent task, at a dollar figure you set, from outside the agent. Want it? **Watch → Custom → Releases** at the top of this page.

## How it counts

- **Task:** one request in a main chat, plus every turn after it (helpers included), until the next request.
- **Repeated read-only check:** same tool, input and result as a call in the previous 20 calls of the chat, with no edit, write or compaction in between.
- **Any repeated call:** same tool and input as an earlier call in the chat, whatever the result.
- **Rewrite after a gap:** a turn 5+ minutes after the previous one that wrote 100,000+ tokens to the cache, at least as many as it read.
- It prints totals only: never prompts, file paths or project names.

## Limits

- Prices are built in as of 8 Dec 2026.
- It counts what's in the local logs.
- Claude Code's own cost counter can show a higher figure: it can carry a running total over from before a chat started, while this script counts each API call once.
- Log formats can change with Claude Code or Codex updates.
- Tested on macOS.

## License

Apache-2.0. See [LICENSE](LICENSE).

Copyright 2026 Astroware Inc
