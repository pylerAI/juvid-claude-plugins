# Juvid for Claude Code

Add [Juvid](https://juvid.ai) video question-answering to your own code. Ask Claude to integrate Juvid and it writes a Juvid API client into your repository, in the language and HTTP library the project already uses: job submission, polling or callbacks, uploads, typed answers (yes/no, choice, score and time ranges), retries and tests that never call the real API.

## Skill

| Skill | What it does | Try |
|---|---|---|
| `integrate` | Reads your repository, then writes the Juvid client, the question set you describe, error handling and tests. | "Add a Juvid brand-safety check to our upload pipeline." |

You can also start it by name with `/juvid:integrate`.

## What the plugin sends and fetches

Nothing. The plugin is instructions and reference documents only: it ships no scripts, starts no servers, calls no API and never reads or handles your Juvid API key. Claude only reads and edits files in your repository, with the permissions you give it in Claude Code.

The code Claude writes calls the Juvid API (`https://juvid.ai/api`) when you run it, with the key you put in your project's own settings or secret store. Juvid's handling of your data is described in its [privacy policy](https://juvid.ai/privacy).

## Using the generated code

1. Create an API key at <https://juvid.ai/console/api-keys> (no account yet? [join the waitlist](https://juvid.ai/waitlist)) and store it the way your project stores other secrets.
2. Each request the code sends is charged to your organization's prepaid Juvid credits by its input tokens; uploading is free and requests that get no answer are not charged. See [pricing](https://juvid.ai/pricing) and your balance under [Billing](https://juvid.ai/console/billing).

## Security

Report vulnerabilities privately as described in [SECURITY.md](https://github.com/pylerAI/juvid-claude-plugins/blob/main/SECURITY.md). If a key leaks, revoke it at <https://juvid.ai/console/api-keys>.

## License

[Apache License 2.0](https://github.com/pylerAI/juvid-claude-plugins/blob/main/LICENSE).
