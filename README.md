# opencode-stats

Statistics for all [OpenCode](https://opencode.ai) sessions in a directory: how many tokens of each kind were spent, how many compactions happened and how long the work took.

The tool reads the OpenCode database (`~/.local/share/opencode/opencode.db`) and only does so in read-only mode. It has no dependencies and needs Python 3.8 or newer. License: [MIT](LICENSE).

## Installation

From GitHub in one command (requires SSH access to GitHub):

```bash
pip install "opencode-stats @ git+ssh://git@github.com/vhaldemar/opencode-stats.git"
```

Or from a local copy of the repository:

```bash
git clone git@github.com:vhaldemar/opencode-stats.git ~/repos/opencode-stats
cd ~/repos/opencode-stats
pip install -e .
```

After that the command is available from any directory:

```bash
opencode-stats                      # current directory
opencode-stats ~/cloudia/cloud/ml/go/ml
```

Without installation it can be run straight from the repository:

```bash
python3 -m opencode_stats ~/cloudia/cloud/ml/go/ml
```

## What is counted

The tool selects the sessions whose `directory` field equals the given directory.

**Tokens.** Counted per model response:

| Kind | Meaning |
|---|---|
| `input` | input tokens without cache reads |
| `output` | output tokens |
| `reasoning` | model reasoning tokens |
| `cache_read` | input tokens read from the cache |
| `cache_write` | input tokens written to the cache |

Tokens of model responses and tokens of compaction requests are counted separately: a compaction also calls the model and spends tokens, but it is not a response to a user message.

**Compactions.** The number of compaction requests, split into automatic and manual.

**Time.** Two figures:

- *Model busy time* — how long the models were responding. When several sessions or subagents ran at the same time, that time is counted once.
- *Active time* — session running time without idle gaps. Gaps between messages shorter than a threshold count as work, longer ones as idle time. The threshold is set by `--gap`, 5 minutes by default.

## Example

```
$ opencode-stats ~/repos/opencode-plugin-yandex-ai-studio
OpenCode sessions in /home/lipkin/repos/opencode-plugin-yandex-ai-studio
sessions: 16
  of them forks: 5

Tokens
  input               15 559 030
  output               1 891 848
  reasoning            2 142 211
  cache_read         638 431 509
  cache_write                  0
  assistant: input 15 438 678, output 1 756 537, reasoning 2 085 546, cache_read 631 870 731, cache_write 0
  compaction: input 120 352, output 135 311, reasoning 56 665, cache_read 6 560 778, cache_write 0

Compactions: 41 (auto: 41)

Model busy time (no overlap): 23h 40m 31s
Active time (gaps under 5 min joined): 28h 19m 20s
```

The output also includes a token breakdown by model and by day, and the list of the largest sessions.

## Options

| Option | Meaning |
|---|---|
| `PATH` | directory of the sessions, current by default |
| `--recursive` | include sessions in subdirectories |
| `--since YYYY-MM-DD` | count only messages from this date on |
| `--gap MINUTES` | an idle gap that does not break active time (5 by default) |
| `--top N` | how many sessions to list, `0` hides the list (10 by default) |
| `--json` | print the result as JSON |
| `--db FILE` | path to the OpenCode database |
| `--version` | program version |

The database is looked up at `$XDG_DATA_HOME/opencode/opencode.db`, or at `~/.local/share/opencode/opencode.db` when the variable is not set.

## Limitations

- **Time is approximate.** It is derived from message creation times rather than from actual idle time, so it depends on `--gap`.
- **Subagent sessions are included** when they are recorded under the same directory.
- **Forks do not double the statistics.** A fork copies the messages of its parent; the copies are recognised by creation time and token counts and are counted once.
- Sessions from the older OpenCode storage schema (`session` table) are included too.
