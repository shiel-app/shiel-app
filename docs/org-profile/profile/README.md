<p align="center">
  <img src="https://raw.githubusercontent.com/shiel-app/shiel-app/main/docs/assets/shiel-banner.svg" alt="Shiel: a private, self-hosted AI workspace. Chat, images and code, on hardware you own." width="100%">
</p>

> **shiel** /ʃiːl/ *noun · Scots*: shelter, refuge, protection.

# Shiel

**An AI workspace that lives on your own hardware.** Chat, image generation and a coding agent in one
installable app, running a local model on a computer you own and shared with the few people you choose. Your
conversations stay on your machine; only the web searches, pages and connectors you use reach the internet.

<p>
  <a href="https://github.com/shiel-app/shiel-app"><b>Get Shiel →</b></a> ·
  <a href="https://shiel.app">shiel.app</a> ·
  <a href="https://docs.shiel.app">docs.shiel.app</a> ·
  <a href="https://github.com/shiel-app/shiel-app#quick-start">Quick start</a> ·
  <a href="https://docs.shiel.app">Linux guide</a>
</p>

## Why Shiel

- 🔒 **Private by default.** The model, your chats and your files never leave your machine.
- ⚡ **One-click setup.** Shiel checks your hardware, picks a model that fits, downloads it and opens in chat.
- 🧰 **Chat, Image and Code, together.** One app, one set of accounts, one consistent interface.
- 👥 **Made for a small group.** Everyone gets their own chats, memories, connectors, gallery and API key.
- 🪶 **Plain and small.** A Python server and plain HTML, CSS and JavaScript. No build step, no framework.

<details>
<summary><b>What's inside</b></summary>

&nbsp;

| | |
|---|---|
| **Chat** | Replies that keep running when the tab closes, web search, profiles with memories you approve, MCP servers, skills and Claude plugins per account |
| **Image** | A render queue and gallery on Draw Things (macOS) or ComfyUI, with Civitai LoRAs |
| **Code** | A coding agent in your browser, sandboxed per session, with Qwen Code and other ACP agents |
| **Model API** | Use the same model from other coding agents, with a key per account |
| **Desktop** | A light native app (Tauri v2) with offline access to your history |
| **Import** | Bring chats over from Hermes Agent or Open WebUI |
| **Accounts** | Email and password, GitHub or Discord sign-in, or Cloudflare Access |

</details>

<details>
<summary><b>Run it in one line</b></summary>

&nbsp;

No `sudo`, no Homebrew, no manual Python setup.

```bash
curl -fsSL https://raw.githubusercontent.com/shiel-app/shiel-app/main/install.sh | bash
```

On Windows (not supported yet, experimental), use PowerShell:

```powershell
irm https://raw.githubusercontent.com/shiel-app/shiel-app/main/install.ps1 | iex
```

Or download **Shiel Desktop** and click *Set up this computer*.

</details>

<details>
<summary><b>Repositories</b></summary>

&nbsp;

| Repository | What it is |
|---|---|
| [**shiel-app**](https://github.com/shiel-app/shiel-app) | The Shiel app: server, web UI, installers and desktop client |
| [**shiel.app**](https://shiel.app) | The website |
| [**docs.shiel.app**](https://docs.shiel.app) | The documentation |

</details>

<details>
<summary><b>Get involved</b></summary>

&nbsp;

- **Try it and tell us what broke.** [Open an issue](https://github.com/shiel-app/shiel-app/issues).
- **Send a pull request.** Read the [contributing notes](https://github.com/shiel-app/shiel-app/blob/main/CONTRIBUTING.md) first.
  The short version: stay dependency-light, follow the design system, add tests.
- **Report a vulnerability** privately through
  [security advisories](https://github.com/shiel-app/shiel-app/security/advisories/new), not a public issue.

</details>

<sub>Shiel is [MIT licensed](https://github.com/shiel-app/shiel-app/blob/main/LICENSE). It runs on
[llama.cpp](https://github.com/ggml-org/llama.cpp) and [Qwen](https://github.com/QwenLM), and renders images with
[Draw Things](https://drawthings.ai) and [ComfyUI](https://github.com/comfyanonymous/ComfyUI).</sub>
