# Codex typing recorder

Records how a person types each prompt in the **Codex CLI** (keys, pauses, deletions, pastes), paired with what Codex
then did and answered. Opt-in, local files only, nothing is uploaded.

Records have the same structure as those of the [Pi recorder](https://github.com/chengqiArchy/pi-typing-recorder)
(`typing_record_v1`), so both can go into one dataset and `tools/typing_records.py` reads both. Two differences:
`codex_version` stands where Pi has `pi_version`, and `prompt_sent` does not occur, because a prompt that Codex reports
differently from what was typed has `replay_ok` false.

## Install

Needs the Codex CLI and Python 3.9+, on Linux or macOS.

```sh
curl -fsSL https://raw.githubusercontent.com/chengqiArchy/codex-typing-recorder/main/install.sh | sh
codex-typing        # start Codex with this instead of codex; all codex arguments work
```

The script adds the plugin to Codex and puts the command `codex-typing` in `~/.local/bin`. Run it again to update. To
read it first, clone this repository and run `./install.sh`. `codex plugin add` alone is not enough: it does not create
the command.

1. The first start asks for consent.
2. Codex then says that hooks need review. **Choose to trust them, or nothing is saved.** If that happens,
   `codex-typing` says so when Codex exits.

Remove it with the lines below. Records stay in `~/.codex/typing-recorder` until you delete them.

```sh
codex plugin remove typing-recorder@typing-recorder
codex plugin marketplace remove typing-recorder
rm ~/.local/bin/codex-typing
```

| Command | Effect |
|---|---|
| `codex-typing rec` | State, number of records, where they are |
| `codex-typing rec on` / `off` | Start or stop recording, also for open windows |
| `codex-typing rec show` | Summary of the last record |
| `codex-typing rec delete` | Delete the last record |
| `codex-typing rec export [file]` | Write all records to one file to hand in |

```sh
python3 tools/typing_records.py FILE.jsonl             # check and list records
python3 tools/typing_records.py --play ID FILE.jsonl   # replay one prompt at its real speed
```

## Why a command and not only a plugin

Codex tells plugins about a prompt when it is submitted. It has no event for the text being typed, so a plugin alone
cannot record typing. There are two parts:

- **`codex-typing`** runs the unchanged `codex` in a pseudo-terminal. It notes the time of each key and reads Codex's
  input box from the screen, which shows what a key really did (completion, recalled prompt, Vim command, remapped key).
- **The plugin's hook** reports session and turn when a prompt is submitted. The answer, tool calls and times then come
  from the session file that Codex writes.

A prompt typed in plain `codex`, the Codex desktop app or an IDE is not recorded.

## Record

One JSON object per line in `~/.codex/typing-recorder/records/`. Positions and lengths count Unicode code points.

| Field | Meaning |
|---|---|
| `prompt` | Text as submitted |
| `prev_answer` | End of Codex's previous answer (up to 4000 characters) |
| `participant`, `session`, `project`, `turn_index` | Random person id, Codex session, hashed folder, earlier prompts in the session |
| `timestamp`, `codex_version`, `platform` | Time of the first key, Codex version, operating system |
| `typing.events[]` | `t` ms since the first key; at `pos` remove `del` characters, insert `ins`; cursor then at `cur` |
| `typing.events[].op` | `type` `delete` `paste` `complete` `undo` `yank` `history` `replace` `external` `move` |
| `typing.submit_ms` | First key to submit |
| `typing.since_prev_answer_ms` | End of the previous run to the first key; null if Codex was working or had not run in this window |
| `typing.replay_ok` | Whether the events rebuild the submitted prompt exactly. **Use only records where it is true** |
| `answer.status` | `completed` `interrupted` (a new message came in) `aborted` `error` `incomplete` `not_delivered` |
| `answer.delivery` | `prompt`, or sent while Codex worked: `steer` (into the running turn), `followUp` (after it) |
| `answer.steps[]` | Texts and tool calls in order; `t_s`, `end_s` and `delivered_s` count seconds from submit |
| `answer.final_answer`, `answer.usage` | Last text, tokens |

Tool results are not saved, only their length. For the first N characters, set `tool_result_chars` to N in
`~/.codex/typing-recorder/config.json`.

## Privacy

- Not saved: cleared drafts, `/` and `!` commands, keys pressed in dialogs, anything outside this window.
- Common key formats, email addresses and the account name in home paths become `█`, also when typed and deleted again.
  This can miss things. Participants should look at their export before handing it in, and send it privately: never
  attach records to an issue here.
- Deleted and pasted text is part of the record. The consent question says so.

## Limits

- Changes are seen when Codex draws them. Plain typing keeps the time of each key; several special keys within one
  frame (about 10 ms) become one event.
- Input methods deliver whole words, so Chinese arrives as committed text, without the letters typed before it.
- If a draft is taller than the window, edits other than typing and backspace may not be followed (`replay_ok` is false).
- Suspending with Ctrl+Z has no effect inside `codex-typing`.
- It reads Codex's screen, so a redesign of the input box can break it. Tested with Codex 0.174.0; after an update, run
  the tests below.

## Test

```sh
python3 -m unittest tests/test_core.py     # no Codex needed
python3 -m unittest tests/test_codex.py    # types into the installed Codex with a local stand-in for the model
```
