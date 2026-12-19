# Harness Bridge

**English** · [Русский](README.ru.md) · [Agent guide](HARNESS-GUIDE.md) · [Components and licenses](NOTICES.md)

[![Release v0.1.2](https://img.shields.io/badge/release-v0.1.2-278354)](https://github.com/EgorKorotaev/harness-bridge/releases/tag/v0.1.2)
[![Telegram](https://img.shields.io/badge/Telegram-private_chat-168DCA?logo=telegram&logoColor=white)](https://t.me/BotFather)
[![MITNC-1.0](https://img.shields.io/badge/license-MITNC--1.0-red)](LICENSE)

Start work in Codex or OpenCode on your computer and pick it up in Telegram. One private bot can follow several projects. Reply to a message to continue that exact session.

![Telegram · Harness Bridge · Codex + OpenCode](https://raw.githubusercontent.com/EgorKorotaev/harness-bridge/main/.github/route.svg)

**Download v0.1.2** · [Windows x64](https://github.com/EgorKorotaev/harness-bridge/releases/download/v0.1.2/Harness-Bridge-0.1.2-windows-x64.zip) · [Linux x86-64](https://github.com/EgorKorotaev/harness-bridge/releases/download/v0.1.2/Harness-Bridge-0.1.2-linux-x86_64.tar.gz) · [SHA-256](https://github.com/EgorKorotaev/harness-bridge/releases/download/v0.1.2/SHA256SUMS.txt)

One configured client is enough. Python is bundled. [Ask an agent to install it](#ask-an-agent-to-set-it-up) · [First conversation](#first-conversation) · [Voice replies](#optional-speech)

**Two projects both named demo?** Even if the latest answer came from the second project, reply to a message from the first to continue there. Reply with `/chats` to see its settings. A standalone message stays in your notes.

**While Harness Bridge is running, anyone with access to your Telegram account can give your agents tasks within their granted permissions. Closing the terminal leaves the bridge running in the background. To stop accepting new tasks, stop the bridge on your computer.**

## Install from an archive

1. Download the matching ZIP for Windows x64 or tar.gz for Linux x86-64 from [Releases](https://github.com/EgorKorotaev/harness-bridge/releases). Compare the SHA-256 digest with the release asset. Extract the entire archive into a new permanent directory. Python and the bridge libraries are included. Keep the launcher, `current` file and `versions` directory together.
2. Open a terminal there. On Windows run `.\harness-bridge.cmd start`. On Linux run `./harness-bridge start`. On Windows you can add `--tray` to request the optional tray. No administrator account, scheduler, graphical session or browser is needed for the terminal workflow.
3. Check the detected clients. Set `HARNESS_BRIDGE_CODEX` or `HARNESS_BRIDGE_OPENCODE` to an absolute executable path before launch to override detection. Use an executable rather than a shell wrapper. On Linux the program must be executable. If a client has no models, configure the client and check its own status.
4. Create a dedicated bot in [BotFather](https://t.me/BotFather). Enter its token at the hidden terminal prompt. Open the displayed link, press Start, send the eight-digit code from the terminal and confirm in that same private chat. A code lasts five minutes with up to five attempts. Cancel with Ctrl+C. Start again for a new code. Keep the token and code out of agent conversations.
5. Keep the terminal open while the bot waits for the code and confirmation. The terminal returns once the receiver has started. Run `status` with the same launcher from a second terminal. A single receiver owns the bot. After reboot, start it manually.

During setup, check marks show completed steps and an arrow marks the current action. Plain terminals get a text version. Set `NO_COLOR=1` to disable color. Pair in an interactive terminal without redirecting output. The one-time code remains in scrollback. If it expires, request a new one in the same window and send the most recent eight digits. Send `/new` in the chat if the menu has not appeared yet.

The bot must be free of other receivers and webhooks. Existing conflicting menus are preserved. To replace a lost token for the same bot, stop the bridge and run `pair` locally. This preserves project bindings and notes. If Windows cannot protect the token, repeat setup under your own interactive Windows login. On Linux use an owner-only data directory.

<details>
<summary>See the setup checklist · Russian example with fictional data</summary>

![Terminal pairing checklist](https://raw.githubusercontent.com/EgorKorotaev/harness-bridge/main/.github/first-run.png)

</details>

## Ask an agent to set it up

> Install Harness Bridge from https://github.com/EgorKorotaev/harness-bridge using HARNESS-GUIDE.md for this version. Find the official release for my OS, verify its digest and extract it under my account. Check the installed clients and offer optional Agent Voice. Leave my provider settings and startup configuration unchanged. Stop before token entry and tell me how to complete the private pairing and undo the installation.

## First conversation

**Active requests.** When Codex or OpenCode starts working on your message, the bot pins the original request. Reply to it to add context. Queued requests wait their turn. A question keeps the pin in place. The bot removes its pin after Telegram confirms the final reply, when the task stops or when you disconnect the session. Unpinning leaves the message in the chat. Active Codex goals have their own cards.

- In Telegram open /new, select a client and check the folder, model and access. You can paste an absolute path in a reply to the folder picker. Confirm creation only after checking the displayed path. A draft can be reopened later. New conversations start with basic access.
- Reply to the conversation card to start the first turn. Reply again to its result to keep working in the same session. A standalone message becomes a local note. Reply to a note with /chats to choose its recipient. Reply to the agent or your own request with /chats for conversation settings.
- /chats lists conversations. From computer and /find use metadata. Open history to read messages directly from the selected client. The client must be available. Browsing alone keeps the existing delivery channel. Continue on computer disconnects Telegram delivery. Finish and clear removes known Telegram messages for that conversation where Telegram allows it.
- /status shows delivery problems. Retrying an uncertain delivery may create a second message. It does not start the task again. /stop interrupts a selected turn and pauses its queue. Use /access and /revoke to manage grants. /help covers attachments, queue controls, cleanup and supported commands.
- The interface follows Telegram by default. Change it in More → General settings → Interface language. User prompts and model responses keep their original language.

## Stop, update and remove

Use `status` or `stop` in place of `start`. Stop disconnects the receiver. Independent client work can continue. Check the per-session summary for transfers that need review. When you return, results completed during the absence stay in client history. A network interruption while the bridge is running preserves pending delivery.

Once a day the receiver checks GitHub Releases. Accept the displayed version, defer it for a day or skip it. The updater verifies the archive, waits for current work, switches the version pointer and starts the receiver. Startup failure triggers rollback. A Git checkout receives a release link. To update manually, stop, extract the new archive to a separate directory and start it. Keep the previous directory for recovery.

Optional MCP tools expose notes, history and delivery to your client. Run `mcp codex on` or `mcp opencode on` with the same launcher. The command keeps a backup beside an existing config and refuses conflicting registrations. Use `off` before moving or deleting the installation. Keep backups private. On uninstall stop the receiver, remove the program directory and retain your data unless you intend to delete it separately.

Data defaults to `%LOCALAPPDATA%\harness-bridge` or `$XDG_DATA_HOME/harness-bridge` (fallback `~/.local/share/harness-bridge`). Override with `HARNESS_BRIDGE_HOME`. The bridge keeps routing IDs, settings, notes and their files. Unconfirmed delivery may temporarily retain content. Outgoing file links must resolve inside the session project. Use `HARNESS_BRIDGE_EXCLUDE` for an additional case-insensitive regular expression excluding paths or text. Keep sensitive projects outside agent access.

## Telegram articles

Ask the agent to send you a separate article with a table and expandable details. Both the `notify` MCP description and the instructions for Telegram turns describe the available formats.

- Use `kind=requested` with `format=rich_html` and an HTML fragment in `text` for headings, tables, links and `<details><summary>…</summary>…</details>`.
- Use `kind=requested` with `format=rich_markdown` for Markdown tables, lists and code.
- Omit `format` or use `text` for regular delivery. For a deferred article, set the format on the final call with the original `request_id`.

Delivery is restricted to the paired owner. Allow up to 32,768 text characters and 500 blocks. Local paths in the text do not trigger uploads. A confirmed HTTP 400 triggers ordinary text pagination. The bridge never resends automatically after an uncertain delivery. Reconnect MCP if the client has cached an older tool description.

## Optional speech

Install [Agent Voice 0.2.1](https://github.com/EgorKorotaev/agent-voice) separately. Select it during setup or use `voice auto`, `voice off` or `voice /absolute/path/to/agent-voice`. The bridge can synthesize locally with the installed environment or use a compatible loopback service. It encodes Ogg/Opus and handles delivery itself. Speech synthesis is Russian. Input audio support depends on the selected Codex model. OpenCode can receive an audio file with a text instruction. Automatic transcription is not guaranteed. If synthesis fails, delivery falls back to text.

## Updating to 0.1.2

If you already installed 0.1.2, keep it. The release uses the same archives. If you installed 0.1.1 from an archive, choose **Update** when the bridge offers 0.1.2 in Telegram. The bridge checks GitHub once a day. It waits for your confirmation before downloading.

To update manually, stop the bridge, extract the verified 0.1.2 package into a new folder and start it with the same user and data directory. If you enabled MCP, disable it using the old launcher before moving and enable it with the new one. Keep the previous folder until you verify the installation.

An in-place version switch via `current` retains the old root `mcp_entry.py`. For Windows paths containing spaces, back up that file and replace the unmodified 0.1.0 launcher with `mcp_entry.py` from the verified new ZIP. Restart your MCP client.

## From source

Python code lives in `src/harness_bridge/`, the Windows tray in `src/tray/`, tests in `tests/` and the builder in `scripts/`. Use Python 3.13 for development.

When upgrading a 0.1.0 checkout, stop the receiver and run `uv pip install -e .` in the same environment. If you registered MCP from this checkout, run `mcp codex off` then `mcp codex on` with the launcher, or substitute `opencode`. Archive users can keep the existing MCP registration.

Install [uv](https://docs.astral.sh/uv/) for your account. From a clean checkout run the following.

```sh
uv venv --python 3.13
uv pip install -e .
```

Use the launcher above or run `.venv/bin/python -m harness_bridge start` on Linux and `.venv\Scripts\python.exe -m harness_bridge start` on Windows. From the same interpreter run `-m unittest discover` for tests or `scripts/build_release.py` for packaging. See [the build guide](NOTICES.md).

## Compatibility and license

Development checks used Windows x64, Ubuntu x86-64 under WSL, Codex CLI 0.177.1 and 0.169.0, and OpenCode 2.5.0. Client APIs may change. OpenCode does not expose a confirmed goal status in the tested schema. Codex goal cards depend on Telegram pin permissions. Review is experimental. See [test boundaries](NOTICES.md).

[MITNC-1.0](LICENSE) grants MIT-style permissions subject to the exclusion of Anthropic and related parties defined in Section 2. Earlier releases retain their original terms. Third-party components retain their own licenses.

## Acknowledgments

Special thanks to [Alesha](https://alesha.pro/) and his «Голова» (*Golova*) for the inspiration. Harness Bridge exists thanks to them. 🦄

[Alesha’s Telegram channel](https://t.me/fuckup_files)

## Feedback

Did you have to tap twice? Tell us what happened after the first tap. Even one example can help us reproduce the problem. English and Russian are welcome. Leave out tokens, pairing codes and private messages.

[Report a bug](https://github.com/EgorKorotaev/harness-bridge/issues/new?template=01-bug.yml) · [Suggest an idea](https://github.com/EgorKorotaev/harness-bridge/issues/new?template=02-idea.yml) · [Suggest a client](https://github.com/EgorKorotaev/harness-bridge/issues/new?template=03-adapter.yml) · [Contribute](https://github.com/EgorKorotaev/harness-bridge/blob/main/CONTRIBUTING.md)
