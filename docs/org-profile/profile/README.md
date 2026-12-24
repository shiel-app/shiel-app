<p align="center">
  <picture>
    <source media="(max-width: 767px)" srcset="https://raw.githubusercontent.com/shiel-app/shiel-app/main/docs/assets/shiel-banner-phone.svg">
    <img src="https://raw.githubusercontent.com/shiel-app/shiel-app/main/docs/assets/shiel-banner.svg" alt="Shiel: a lightweight agentic workspace. Chat, code and images with open models, on a computer you own." width="100%">
  </picture>
</p>

> **shiel** /ʃiːl/ *noun · Scots*: shelter, refuge, protection.

# Shiel

**A lightweight agentic workspace.** Chat, code and images with open models, on a computer you own. With a local
model, your chats and files stay on the computer that runs Shiel. Web search (on by default), connectors,
notifications, downloads, update checks and any cloud model or agent you add use the internet.
([Full list](https://docs.shiel.app/security/#what-leaves))

<p>
  <a href="https://github.com/shiel-app/shiel-app"><b>Get Shiel</b></a> ·
  <a href="https://shiel.app">shiel.app</a> ·
  <a href="https://docs.shiel.app">docs.shiel.app</a> ·
  <a href="https://github.com/shiel-app/shiel-app#quick-start">Quick start</a>
</p>

## Why Shiel

- **Private by default.** A local model runs on your computer, and your chats and files stay there with it.
- **One click to set up.** Shiel checks your hardware, picks a model that fits, downloads it and opens in chat.
- **Chat, Image and Code together.** One app and one set of accounts.
- **For a small group.** Each person gets their own chats, memories, connectors, gallery and API key.
- **Small on purpose.** A Python server and plain HTML, CSS and JavaScript. No build step, no framework.

<details>
<summary><b>What's inside</b></summary>

&nbsp;

| | |
|---|---|
| **Chat** | Replies that keep running when the tab closes, web search, profiles with memories you approve, MCP servers, skills and Claude plugins per account |
| **Image** | A render queue and gallery on Draw Things (macOS) or ComfyUI, with Civitai LoRAs |
| **Code** | The built-in Shiel Code agent or Claude Code; Qwen Code and other ACP agents are experimental. Commands run in a sandbox on macOS, and on Linux once you [install bubblewrap](https://docs.shiel.app/code/#bubblewrap-on-linux) |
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

Or download [**Shiel Desktop**](https://github.com/shiel-app/shiel-app/releases) for macOS, Debian or Ubuntu and click
**Get started**. Installing the Linux `.deb` needs `sudo`. Windows 11 is coming in 0.1.x.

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
