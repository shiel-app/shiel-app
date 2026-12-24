<p align="center">
  <picture>
    <source media="(max-width: 767px)" srcset="docs/assets/shiel-banner-phone.svg">
    <img src="docs/assets/shiel-banner.svg" alt="Shiel: a lightweight agentic workspace. Chat, code and images with open models, on a computer you own." width="100%">
  </picture>
</p>

<p align="center">
  <a href="LICENSE"><img alt="License: MIT" src="https://img.shields.io/badge/license-MIT-F2F2F0?style=flat-square&labelColor=0A0A0B"></a>
  <a href="https://github.com/shiel-app/shiel-app/releases"><img alt="Release" src="https://img.shields.io/github/v/release/shiel-app/shiel-app?include_prereleases&style=flat-square&labelColor=0A0A0B&color=F2F2F0"></a>
  <img alt="Runs on macOS and Linux" src="https://img.shields.io/badge/runs%20on-macOS%20%C2%B7%20Linux-F2F2F0?style=flat-square&labelColor=0A0A0B">
  <img alt="GPU: Apple Silicon, NVIDIA, AMD or none" src="https://img.shields.io/badge/GPU-Apple%20%C2%B7%20NVIDIA%20%C2%B7%20AMD%20%C2%B7%20none-F2F2F0?style=flat-square&labelColor=0A0A0B">
</p>

<p align="center">
  <a href="https://shiel.app">Website</a> ·
  <a href="https://docs.shiel.app">Docs</a> ·
  <a href="#quick-start">Quick start</a> ·
  <a href="CHANGELOG.md">Changelog</a>
</p>

**A lightweight agentic workspace.** Chat, code and images with open models, on a computer you own. Use it from
your phone through your own Tailscale or domain, and share it with people who each get their own account.

<picture>
  <source media="(max-width: 767px)" srcset="docs/assets/screenshot-chat-phone.png">
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/screenshot-chat-dark.png">
  <img alt="Shiel's chat screen, with sample content: a question about SQLite and PostgreSQL, and a reply with a comparison table, above the message box." src="docs/assets/screenshot-chat-light.png">
</picture>

## At a glance

| | |
|---|---|
| **Private by default** | With a local model, your chats and files stay on the computer that runs Shiel. Web search (on by default), connectors, notifications, downloads, update checks and any cloud model or agent you add use the internet. ([Full list](https://docs.shiel.app/security/#what-leaves)) |
| **Any hardware, any engine** | Apple Silicon, NVIDIA, AMD or just a CPU, on macOS or Linux, with Windows coming in 0.1.x. On Linux with an NVIDIA or AMD card, custom setup can benchmark the engines and keep the fastest. |
| **Open models, your choice** | Qwen, Gemma or any GGUF you already have, plus Ollama or LM Studio. Several models load and swap as needed. |
| **One click to set up** | The desktop app or a one-line installer downloads what it needs, with no CUDA or ROCm toolkit to install. The one-line installer needs no `sudo`; installing the Linux `.deb` does. |
| **Built for your phone** | Reach it through your own Tailscale or domain and install it to the Home Screen. Replies keep running when the phone sleeps, and push notifications say when they're done. |
| **Bring your tools** | MCP servers, skills and Claude plugins per account, with OAuth sign-in and per-tool approval. |
| **For a small group** | Separate accounts, chats, memories and API keys. Sign in with a password, GitHub or Discord. |
| **Bring your history** | Import from Open WebUI or Hermes Agent. Memories live as Markdown in an Obsidian vault you can edit. |

## Runs on what you have

<p align="center">
  <picture>
    <source media="(max-width: 767px)" srcset="docs/assets/runs-anywhere-phone.png">
    <img src="docs/assets/runs-anywhere.png" alt="Hardware and its default engine: Apple silicon runs llama.cpp with Metal, NVIDIA runs llama.cpp with CUDA, AMD runs llama.cpp with Vulkan, and a computer with no GPU runs llama.cpp on the CPU. Experimental engines: Strata and Basalt on NVIDIA, Radiance and ROCm on AMD. Runs on macOS and Linux; Ollama, LM Studio and llama-server also work. Open models: Qwen4 35B-A3B, Gemma 4 26B-A4B, 12B and E4B, Qwen3.5 9B and 4B, or any GGUF you already have. Needs 8 GB of memory or more." width="100%">
  </picture>
</p>

Shiel isn't tied to one model or one kind of GPU. Setup reads your memory and graphics card, offers
**Faster**, **Balanced** or **Smarter**, and picks the model, quantization and context length to match, from an
8 GB laptop up. The **Model Broker** keeps several models on hand and swaps them in as each chat, image job or
coding session needs them, and other coding agents can use them through OpenAI- and Anthropic-compatible APIs,
with a key per account.

## Supported platforms

**Supported** means we test it and fix what breaks. **Experimental** means it usually works, but expect rough edges.
Version 0.1.0 ships for Mac and Linux; Windows 11 (x64) is coming in 0.1.x, and `install.ps1` is not supported yet.

| | Supported | Experimental |
|---|---|---|
| **Computer** | macOS on Apple Silicon, Ubuntu and Debian | Intel Macs, other Linux distributions, Linux arm64 |
| **Chat engine** | llama.cpp (Metal, CUDA, Vulkan, CPU) | Strata, Basalt, Radiance, ROCm builds, MLX |
| **Images** | Draw Things on Mac, ComfyUI on Linux | ComfyUI on Mac |
| **Code agents** | Shiel Code, Claude Code | Qwen Code, OpenCode, other ACP agents |

Setup marks experimental choices. See [Hardware, engines and models](https://docs.shiel.app/hardware/) for the full matrix.

## Three modes, one app

<p align="center">
  <picture>
    <source media="(max-width: 767px)" srcset="docs/assets/modes-phone.png">
    <img src="docs/assets/modes.png" alt="The three modes, drawn with sample content. Chat: a question about open issues, answered with a GitHub connector, above the message box with the Answers and Search controls. Code: an edit to a file, and a card that asks for approval to run a test command, with the buttons Allow for session, Reject and Allow. Image: a finished picture of a cabin beside the queue." width="100%">
  </picture>
</p>

- **Chat.** Web search and a page reader, file and image uploads, profiles with their own instructions and
  memories you approve, routines and reminders, and Fast, Balanced or Quality answers, where Quality checks
  its own work before you see it.
- **Image** *(optional)*. A render queue with live previews and a gallery per account. FLUX.2 klein, Krea 2
  and SDXL run on Draw Things or ComfyUI, and Civitai LoRAs install from the app or from chat.
- **Code** *(optional)*. The built-in Shiel Code agent or Claude Code; Qwen Code, OpenCode and other Agent
  Client Protocol agents are experimental. In Manual mode, the default, edits inside the project go ahead and commands
  wait for you to tap Allow, even from your phone. Commands run in a Seatbelt sandbox on macOS. On Linux, the sandbox
  needs bubblewrap for every Code agent, which you [install yourself](https://docs.shiel.app/code/#bubblewrap-on-linux).

Guides: [Chat](https://docs.shiel.app/chat/), [Image](https://docs.shiel.app/image/), [Code](https://docs.shiel.app/code/).

## Quick start

> [!NOTE]
> Shiel is in public beta. Back up your data before upgrading, and please
> [report issues](https://github.com/shiel-app/shiel-app/issues).

**Shiel Desktop** (no terminal). Download it from [Releases](https://github.com/shiel-app/shiel-app/releases):
the `.dmg` for macOS or `.deb` for Debian and Ubuntu (x86-64 or arm64). Open it and click **Get started**. The Mac
app is signed and notarized. It checks GitHub for a new version at start and once a day, and installs one only
when you click. Beta 1 and beta 2 of the Mac app can't update themselves, so download the new one. The Linux
`.deb` doesn't update itself. Updating the app doesn't update the server it set up: run `shiel update` too.

**One-line install** (opens the Setup Wizard in your browser):

```bash
curl -fsSL https://raw.githubusercontent.com/shiel-app/shiel-app/main/install.sh | bash
```

The installer installs the newest published release (a pre-release while only betas exist), the same
releases `shiel update` follows. If GitHub's release list can't be read it says so and installs `main`. Set
`SHIEL_REPO_BRANCH=<branch or tag>` to pick another version.

Then `shiel` opens the app, and `shiel setup`, `shiel status`, `shiel update` and `shiel uninstall` do what they
say. [Install in depth](https://docs.shiel.app/install/) covers requirements and installing by hand, and
[Run and maintain](https://docs.shiel.app/maintain/) lists every command.

> [!WARNING]
> Until you turn on sign-in, Shiel only answers the computer it runs on. To use it from your phone or share it,
> set up [accounts and sign-in](https://docs.shiel.app/domain/) first, then reach it through your own Tailscale
> or domain. In 0.1.0-beta.3, turning on sign-in hides chats made without it; they stay on the computer.
> See [Phones and sharing](https://docs.shiel.app/sharing/).

## Documentation

| Read | For |
|---|---|
| [Quick start](https://docs.shiel.app/quick-start/) | From download to your first reply |
| [Setup and models](https://docs.shiel.app/setup/) | The wizard, choosing a model, adding Image and Code |
| [Phones and sharing](https://docs.shiel.app/sharing/) | Tailscale on each phone, adding people, what an admin can see |
| [Your own domain](https://docs.shiel.app/domain/) | Using Shiel from your phones, away from home |
| [Security and privacy](https://docs.shiel.app/security/) | What stays on your computer, what leaves it, who can see what |
| [Backups](https://docs.shiel.app/maintain/#backups) | What to back up, including `~/Shiel Vaults` (memories and profile text), and how to move |
| [Code](https://docs.shiel.app/code/) | Approval modes and the sandbox |
| [Troubleshooting](https://docs.shiel.app/troubleshooting/) | Symptoms, causes and fixes |

## Contributing

Issues and pull requests are welcome. Read [CONTRIBUTING.md](CONTRIBUTING.md) first: keep it dependency-light (no build step, no
front-end framework), add tests for server changes and run `venv/bin/python -m unittest discover tests` before opening a pull request.
The public repository carries only a subset of the maintainers' tests, so a green CI run does not cover every
path (Code git, the sandbox, the model broker, macOS-only Seatbelt).

## Security

Report vulnerabilities privately through
[GitHub's security advisories](https://github.com/shiel-app/shiel-app/security/advisories/new), not in a public
issue.

## License

[MIT](LICENSE). Vendored libraries and fonts keep their own licenses, and image models have their own terms
(FLUX.2 klein is non-commercial; see [image generation](https://docs.shiel.app/image/)).
See [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md) for the vendored packages and their licenses, and
[CONTRIBUTING.md](CONTRIBUTING.md) for how to contribute.

Built with [llama.cpp](https://github.com/ggml-org/llama.cpp), [Qwen](https://github.com/QwenLM),
[Qwen Code](https://github.com/QwenLM/qwen-code), [ComfyUI](https://github.com/comfyanonymous/ComfyUI),
[Draw Things](https://drawthings.ai), [MLX](https://github.com/ml-explore/mlx),
[mflux](https://github.com/filipstrand/mflux) and [Tauri](https://tauri.app), and set in Inter (Rasmus
Andersson, OFL) and Uncut Sans (Kasper Nordkvist, OFL).
