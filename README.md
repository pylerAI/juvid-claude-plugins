# Juvid plugins for Claude Code

Ask questions about videos from Claude Code with the [Juvid](https://juvid.ai) API — find when something appears, check brand safety, classify and score videos — or have Claude add Juvid calls to your own code.

## Install

1. Create an API key at <https://juvid.ai/console/api-keys> (no account yet? [join the waitlist](https://juvid.ai/waitlist)) and export it in the shell that starts Claude Code:

   ```bash
   export JUVID_API_KEY=jv_live_...
   ```

2. In Claude Code:

   ```
   /plugin marketplace add pylerAI/juvid-claude-plugins
   /plugin install juvid@juvid
   ```

Requires Python 3.9+ on your `PATH` (standard library only; nothing to install).

The Claude plugin directory lists a code-writing edition (the `integrate` skill only, from the [`directory`](https://github.com/pylerAI/juvid-claude-plugins/tree/directory) branch). Install from this marketplace for the full plugin.

## What you can ask

| Skill | Try |
|---|---|
| `ask-video` | "When does the lipstick appear in ~/Downloads/review.mp4, and is the mood positive?" |
| | "Score the videos in links.txt for brand safety and give me a table." |
| | "Watch this live stream (.m3u8) for a minute and tell me when a logo shows up." |
| `integrate` | "Add a Juvid brand-safety check to our upload pipeline." |

Each video Claude analyzes is charged to your prepaid Juvid credits by its input tokens. Claude tells you how many videos it will analyze and waits for your yes, reports what each answer cost (`usage.cost_usd`), and requests that get no answer are not charged. See [pricing](https://juvid.ai/pricing) and your balance under [Billing](https://juvid.ai/console/billing).

## Privacy

Videos and questions go to the Juvid API under your key. Local files and video links are uploaded to your organization's Juvid storage first (uploading is free) and stay there so you can ask about them again; Claude deletes them only when you ask. See the [privacy policy](https://juvid.ai/privacy).

## Development

```bash
python3 -m unittest discover -s tests
claude plugin validate --strict .
```

Behaviour evals (`evals/juvid/`) check that Claude asks before anything is charged. They live outside the plugin folder so they are not shipped with it; `scripts/run-evals.sh` copies the plugin and the evals into a temporary folder and runs them there. They run Claude
in a sandbox with no Juvid key and no network to Juvid, so nothing is charged; they do use your
Claude usage (about $0.1 per run).

```bash
python3 evals/juvid/scripts/make_history.py   # after editing ask-video/SKILL.md
scripts/run-evals.sh --allow-tools Bash --no-publish
```

## License

[Apache License 2.0](LICENSE).
