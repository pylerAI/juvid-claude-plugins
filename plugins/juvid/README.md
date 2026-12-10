# Juvid for Claude Code

Ask questions about videos from Claude Code with the [Juvid](https://juvid.ai) API — find when something appears, check brand safety, classify and score videos — or have Claude add Juvid calls to your own code.

## Skills

| Skill | What it does | Try |
|---|---|---|
| `ask-video` | Uploads the videos you point to, asks Juvid your questions about them and explains the answers. | "When does the lipstick appear in ~/Downloads/review.mp4, and is the mood positive?" |
| `integrate` | Writes a Juvid client into your repository, in its own language and HTTP library, with tests that never call the real API. It sends nothing itself. | "Add a Juvid brand-safety check to our upload pipeline." |

## Setup

1. Create an API key at <https://juvid.ai/console/api-keys> (no account yet? [join the waitlist](https://juvid.ai/waitlist)).
2. Set it as `JUVID_API_KEY` in the environment that starts Claude Code, for example in your shell profile, and restart Claude Code. Never paste the key into the chat: the plugin reads it from the environment and never prints, logs or writes it.
3. Python 3.9 or later must be on your `PATH`. The bundled script uses only the standard library; nothing is installed.

## Cost

Uploading is free. Each video Claude analyzes is charged to your organization's prepaid Juvid credits by its input tokens. Claude tells you how many videos it will analyze and waits for your yes before anything is charged, and reports what each answer cost (`usage.cost_usd`). Requests that get no answer are not charged. See [pricing](https://juvid.ai/pricing) and your balance under [Billing](https://juvid.ai/console/billing).

## What the plugin sends and fetches

The `ask-video` skill runs `skills/ask-video/scripts/juvid.py`. That script is the only part of the plugin that uses the network, and it talks to these places only:

| Destination | What goes there | When |
|---|---|---|
| Juvid API, `https://juvid.ai/api/v1/...` | Your API key (in the `Authorization` header), the video files you point to (uploaded to your organization's Juvid storage), your questions, and requests to list, read or delete your own uploads, folders and jobs. | Each command you approve. |
| A video URL you give Claude | A plain `GET` for that file, without your API key. The file is saved to a temporary folder, uploaded to Juvid, and the temporary copy is deleted. | Only for links you give. |

Nothing else is sent: no telemetry, no analytics, no other hosts. Requests carry the user agent `juvid-claude-plugin/<version>`.

On your machine the script keeps small progress files for background uploads and jobs in your temporary folder (`juvid-batches`, owner-only). It removes each one when you collect its result.

Uploaded videos stay in your organization's Juvid storage so you can ask about them again. Claude deletes uploads only when you ask. Juvid's handling of your data is described in its [privacy policy](https://juvid.ai/privacy).

## Security

Report vulnerabilities privately as described in [SECURITY.md](https://github.com/pylerAI/juvid-claude-plugins/blob/main/SECURITY.md). If a key leaks, revoke it at <https://juvid.ai/console/api-keys>.

## License

[Apache License 2.0](https://github.com/pylerAI/juvid-claude-plugins/blob/main/LICENSE).
