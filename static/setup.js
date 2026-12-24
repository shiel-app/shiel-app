/* Shiel first-run setup wizard.
   Connects to setup_server.py (/api/setup/*) automatically when served live, and falls back to
   mocked prototype preview mode when opened statically or with ?prototype=1. */
(() => {
  "use strict";
  const $ = (s, r = document) => r.querySelector(s);
  const ico = (id) => `<svg aria-hidden="true"><use href="#i-${id}"/></svg>`;
  const esc = (s) => String(s).replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));
  const fmt = (gb) => (gb >= 100 ? gb.toFixed(0) : gb.toFixed(1)) + " GB";
  const fmtSize = (gb) => (gb < 1 ? Math.round(gb * 1024) + " MB" : fmt(gb));
  const fmtDisk = (gb) => (gb >= 1000 ? (gb / 1000).toFixed(1) + " TB" : Math.round(gb) + " GB");
  const fmtRange = (a, b) => (Math.round(a) === Math.round(b) ? `about ${Math.round(a)} GB` : `about ${Math.round(a)}–${Math.round(b)} GB`);
  const ext = (href, label) => `<a href="${href}" target="_blank" rel="noopener">${label}${ico("ext")}</a>`;

  // ------------------------------------------------------------------ fallback prototype data
  const LINUX_PATHS = [["Settings", "~/.config/shiel"], ["App and data", "~/.local/share/shiel-app"],
    ["Models", "~/.local/share/shiel-app/models"], ["Logs", "journalctl --user -u shiel-app"]];
  const LLAMA_NOTE = { ok: false, t: "No llama.cpp yet", d: "Setup downloads it for you" };
  const NO_NODE = { k: "node", t: "No Node.js", d: "Code mode needs Node.js 20 or newer", fixT: "Node.js 22.12", fixD: "Ready for Code mode" };
  const NO_DOCKER = { k: "docker", t: "No Docker", d: "Only needed to run SearXNG web search here", fixT: "Docker 27.3", fixD: "Setup can run SearXNG search in it" };
  const MACHINES = {
    mac: {
      name: "MacBook Pro, M1 Max, 64 GB", os: "macOS 26.1", osKind: "mac", host: "macbook",
      facts: [["System", "macOS 26.1 (Apple Silicon)"], ["Processor", "Apple M1 Max, 10 cores"], ["Memory", "64 GB, shared by CPU and GPU"],
        ["Graphics", "32-core GPU (Metal)"], ["Free disk", "412 GB on Macintosh HD"]],
      pools: [{ id: "main", label: "Unified memory", gb: 64, sys: 8 }], disk: 412,
      found: [{ ok: true, t: "Ollama is running", d: "Port 11434, with 2 models" }, { ok: true, t: "Node.js 22.12", d: "Ready for Code mode" },
        { ok: true, t: "Tailscale", d: "Signed in to your tailnet" }, LLAMA_NOTE, { ok: false, t: "No Draw Things CLI", d: "Setup can install it for images" }, NO_DOCKER],
      has: { ollama: true, node: true, tailscale: true, xcode: true }, accel: "mac",
      llama: { build: "macOS arm64, Metal", mb: 34 }, torch: "PyTorch for Apple Silicon (MPS)",
      svc: "launchd agent", svcPath: "~/Library/LaunchAgents/local.shiel.app.plist",
      paths: [["Settings", "~/.config/shiel"], ["App and data", "~/.local/share/shiel-app"],
        ["Models", "~/.local/share/shiel-app/models"], ["Logs", "~/Library/Logs/shiel"]],
      ip: "192.168.1.23", tailscaleDns: "macbook.your-tailnet.ts.net",
      ollamaTags: [{ tag: "qwen3:30b-a3b", gb: 18.6 }, { tag: "gemma3:27b", gb: 17.4 }],
      defaults: { model: "qwen4-35b-a3b", ctx: 128, parallel: 2, images: ["flux2"], comfy: "install" },
    },
    rtx: {
      name: "Desktop, RTX 4090, 64 GB RAM", os: "Ubuntu 24.04", osKind: "linux", host: "desktop",
      facts: [["System", "Ubuntu 24.04 LTS (x64)"], ["Processor", "AMD Ryzen 9 7950X, 16 cores"], ["Memory", "64 GB RAM"],
        ["Graphics", "NVIDIA GeForce RTX 4090, 24 GB (CUDA 12.8, driver 570)"], ["Free disk", "1.8 TB on /home"]],
      pools: [{ id: "vram", label: "GPU memory", gb: 24, sys: 0.8 }, { id: "ram", label: "System RAM", gb: 64, sys: 6 }], disk: 1830,
      found: [{ ok: true, t: "ComfyUI is running", d: "Port 8188, installed in ~/ComfyUI" }, { ok: true, t: "Docker 27.3", d: "Setup can run SearXNG search in it" },
        NO_NODE, LLAMA_NOTE],
      has: { comfy: true, docker: true }, accel: "cuda", flaky: true,
      llama: { build: "Linux x64, CUDA 12", mb: 612 }, torch: "PyTorch for CUDA 12.8",
      svc: "systemd user unit", svcPath: "~/.config/systemd/user/shiel-app.service", paths: LINUX_PATHS,
      ip: "192.168.1.40", ollamaTags: [],
      defaults: { model: "qwen4-35b-a3b", ctx: 64, parallel: 2, images: ["wai", "flux2"], comfy: "existing" },
    },
    amd: {
      name: "Workstation, Radeon AI PRO R9700, 32 GB RAM", os: "Ubuntu 24.04", osKind: "linux", host: "workstation",
      facts: [["System", "Ubuntu 24.04 LTS (x64)"], ["Processor", "Intel Core i7-12700K, 12 cores"], ["Memory", "32 GB RAM"],
        ["Graphics", "AMD Radeon AI PRO R9700, 32 GB (Vulkan)"], ["Free disk", "740 GB on /home"]],
      pools: [{ id: "vram", label: "GPU memory", gb: 32, sys: 0.8 }, { id: "ram", label: "System RAM", gb: 32, sys: 5 }], disk: 740,
      found: [{ ok: true, t: "Node.js 20.18", d: "Ready for Code mode" },
        { k: "rocm", t: "No ROCm", d: "Image generation on this GPU needs it", fixT: "ROCm 6.4", fixD: "Image generation can use the GPU" }, NO_DOCKER, LLAMA_NOTE],
      has: { node: true }, accel: "rocm",
      llama: { build: "Linux x64, Vulkan", mb: 41 }, torch: "PyTorch for ROCm 6.4",
      svc: "systemd user unit", svcPath: "~/.config/systemd/user/shiel-app.service", paths: LINUX_PATHS,
      ip: "192.168.1.41", ollamaTags: [],
      defaults: { model: "qwen4-35b-a3b", ctx: 64, parallel: 2, images: ["wai"], comfy: "install" },
    },
    cpu: {
      name: "Mini PC, no GPU, 16 GB RAM", os: "Debian 12", osKind: "linux", host: "minipc",
      facts: [["System", "Debian 12 (x64)"], ["Processor", "Intel N100, 4 cores"], ["Memory", "16 GB RAM"],
        ["Graphics", "Integrated or none (models run on the processor)"], ["Free disk", "96 GB on /"]],
      pools: [{ id: "ram", label: "System RAM", gb: 16, sys: 4 }], disk: 96,
      found: [{ ok: false, t: "No GPU for models", d: "Models run on the processor" }, NO_NODE, NO_DOCKER, LLAMA_NOTE],
      has: {}, accel: "cpu",
      llama: { build: "Linux x64, CPU", mb: 28 }, torch: "PyTorch for CPU",
      svc: "systemd user unit", svcPath: "~/.config/systemd/user/shiel-app.service", paths: LINUX_PATHS,
      ip: "192.168.1.52", ollamaTags: [],
      defaults: { model: "qwen3.5-4b", ctx: 16, parallel: 1, images: [], comfy: "install" },
    },
    win: {
      name: "Windows laptop, no GPU, 16 GB RAM", os: "Windows 11", osKind: "windows", host: "laptop",
      facts: [["System", "Windows 11 (x64)"], ["Processor", "Intel Core i5-1235U, 10 cores"], ["Memory", "16 GB RAM"],
        ["Graphics", "Integrated (models run on the processor)"], ["Free disk", "212 GB on C:"]],
      pools: [{ id: "ram", label: "System RAM", gb: 16, sys: 4 }], disk: 212,
      found: [{ ok: false, t: "No GPU for models", d: "Models run on the processor" }, NO_NODE, NO_DOCKER, LLAMA_NOTE,
        { k: "tailscale", t: "No Tailscale", d: "Only needed to reach Shiel from your phone", fixT: "Tailscale", fixD: "Signed in" }],
      has: {}, accel: "cpu",
      llama: { build: "Windows x64, CPU", mb: 28 }, torch: "PyTorch for CPU",
      svc: "Windows scheduled task", svcPath: "Task Scheduler, Shiel", paths: [["Settings", "%APPDATA%\\shiel"], ["App and data", "%LOCALAPPDATA%\\shiel-app"],
        ["Models", "%LOCALAPPDATA%\\shiel-app\\models"], ["Logs", "%LOCALAPPDATA%\\shiel-app\\logs"]],
      ip: "192.168.1.60", ollamaTags: [],
      defaults: { model: "qwen3.5-4b", ctx: 16, parallel: 1, images: [], comfy: "install" },
    },
  };

  // Install help for anything the user installs themselves: steps per OS, then official docs.
  const HOWTO = {
    rocm: { title: "How to install ROCm", steps: { linux: [
      ["Follow AMD's guide for Radeon cards on Ubuntu 24.04. It installs the amdgpu driver and ROCm."],
      ["Let your account use the GPU:", "sudo usermod -aG render,video $USER"],
      ["Log out and back in, then check that ROCm sees the card:", "rocminfo | grep -i gfx"]] },
      links: [["https://rocm.docs.amd.com/projects/radeon-ryzen/en/latest/", "AMD: ROCm for Radeon and Ryzen"]] },
    node: { title: "How to install Node.js", steps: {
      mac: [["With Homebrew:", "brew install node"], ["No Homebrew? Download the installer directly from nodejs.org."]],
      windows: [["Download and run the LTS installer from nodejs.org."]],
      linux: [["Your distribution's Node.js is often too old. Install nvm for your account only:",
        "curl -o- https://raw.githubusercontent.com/nvm-sh/nvm/v0.40.3/install.sh | bash"], ["Open a new terminal, then:", "nvm install 22"]] },
      links: [["https://nodejs.org/en/download", "nodejs.org downloads"], ["https://github.com/nvm-sh/nvm", "nvm"]] },
    docker: { title: "How to install Docker", steps: {
      mac: [["Install Docker Desktop, open it once, and leave it running."]],
      windows: [["Install Docker Desktop for Windows, open it once, and leave it running."]],
      linux: [["Docker's install script sets up Docker Engine:", "curl -fsSL https://get.docker.com | sh"],
        ["Let your account run containers, then log out and back in:", "sudo usermod -aG docker $USER"]] },
      links: [["https://docs.docker.com/engine/install/", "Docker Engine install guide"], ["https://www.docker.com/products/docker-desktop/", "Docker Desktop"]] },
    tailscale: { title: "How to install Tailscale", steps: {
      mac: [["Install the Tailscale app and sign in."]],
      windows: [["Install Tailscale for Windows and sign in."]],
      linux: [["Install it:", "curl -fsSL https://tailscale.com/install.sh | sh"], ["Sign in to your tailnet:", "sudo tailscale up"]] },
      links: [["https://tailscale.com/download", "Tailscale downloads"]] },
    cloudflare: { title: "How to set up Cloudflare Tunnel and Access", steps: { any: [
      ["Create a tunnel and route a hostname, such as chat.example.com, to http://127.0.0.1:8090."],
      ["Add a self-hosted Access application for that hostname, with a policy listing who may sign in."],
      ["Copy your team domain and the application's AUD tag into the fields above."]] },
      links: [["https://developers.cloudflare.com/cloudflare-one/networks/connectors/cloudflare-tunnel/get-started/create-remote-tunnel/", "Create a tunnel"],
        ["https://developers.cloudflare.com/cloudflare-one/access-controls/applications/http-apps/self-hosted-public-app/", "Add an Access application"]] },
    drawthings: { title: "Installing draw-things-cli by hand", steps: { mac: [
      ["Download the release build (v26.1128 or newer) into ~/.local/bin:",
        "mkdir -p ~/.local/bin && curl -fL -o ~/.local/bin/draw-things-cli https://github.com/drawthingsai/draw-things-community/releases/download/v26.1128.0/draw-things-cli"],
      ["Make it runnable, then check it starts:", "chmod +x ~/.local/bin/draw-things-cli && ~/.local/bin/draw-things-cli --version"]] },
      links: [["https://github.com/drawthingsai/draw-things-community/releases", "draw-things-cli releases"], ["https://drawthings.ai", "Draw Things"]] },
    hf: { title: "How to get a Hugging Face token", steps: { any: [
      ["Sign in to Hugging Face, open each model's page (the license links above) and accept its license."],
      ["Create an access token of type Read, and paste it here."]] },
      links: [["https://huggingface.co/settings/tokens", "Hugging Face access tokens"]] },
    brave: { title: "How to get a Brave Search API key", steps: { any: [
      ["Sign up for the Brave Search API. The free plan is enough for a few people."], ["Create a key in the dashboard and paste it here."]] },
      links: [["https://brave.com/search/api/", "Brave Search API"]] },
    searxng: { title: "Running SearXNG yourself", steps: { any: [
      ["Run it with Docker, and turn on JSON results in its settings.yml (search: formats: [html, json]). Then enter its address here."]] },
      links: [["https://docs.searxng.org/admin/installation-docker.html", "SearXNG Docker install"]] },
    comfy: { title: "Installing ComfyUI by hand", steps: { any: [
      ["Clone ComfyUI, make a Python environment in its folder, and install PyTorch for your GPU, then ComfyUI's requirements. Point setup at that folder."]] },
      links: [["https://docs.comfy.org/installation/manual_install", "ComfyUI manual install"], ["https://github.com/Comfy-Org/ComfyUI", "ComfyUI on GitHub"]] },
  };

  // Static-preview fallback, small to large; live setup replaces it with the server catalog (which also lists legacy models).
  let CHAT_MODELS = [
    {"id": "qwen3.5-4b", "name": "Qwen3.5 4B", "license": "Apache-2.0", "commercial_ok": true, "repo": "unsloth/Qwen3.5-4B-GGUF", "params": 4.0, "sizeParams": 4.2, "moe": false, "vision": true, "lora": false, "mmprojGB": 0.63, "kvKB": 32, "kv": {"kvBytesPerToken": 32768, "swaBytesPerToken": 0, "swaWindow": 0}, "files": {"Q8_0": {"gb": 4.17}, "Q6_K": {"gb": 3.28}, "Q5_K_M": {"gb": 2.93}, "Q4_K_M": {"gb": 2.55}, "Q3_K_M": {"gb": 2.14}, "IQ2_M": {"gb": 1.64}}, "rank": 6, "alt_for": ["gemma-4-e4b"], "alt_tag": "Faster", "desc": "The fastest model here, for everyday chat on 8 GB. Weaker at code and long agent tasks. Reads images."},
    {"id": "gemma-4-e4b", "name": "Gemma 4 E4B", "license": "Apache-2.0", "commercial_ok": true, "repo": "unsloth/gemma-4-E4B-it-GGUF", "params": 7.5, "sizeParams": 7.6, "moe": false, "vision": true, "lora": false, "mmprojGB": 0.92, "kv_type": "f16", "kvKB": 28, "kv": {"kvBytesPerToken": 28672, "swaBytesPerToken": 143360, "swaWindow": 512}, "files": {"Q8_0": {"gb": 7.63}, "Q6_K": {"gb": 6.59}, "Q5_K_M": {"gb": 5.11}, "Q4_K_M": {"gb": 4.64}, "Q3_K_M": {"gb": 3.78}, "IQ2_M": {"gb": 3.3}}, "rank": 5, "desc": "The strongest small model, and the best of the small ones at code. Reads images."},
    {"id": "qwen3.5-9b", "name": "Qwen3.5 9B", "license": "Apache-2.0", "commercial_ok": true, "repo": "unsloth/Qwen3.5-9B-GGUF", "params": 9.0, "sizeParams": 8.7, "moe": false, "vision": true, "lora": false, "mmprojGB": 0.86, "kvKB": 32, "kv": {"kvBytesPerToken": 32768, "swaBytesPerToken": 0, "swaWindow": 0}, "files": {"Q8_0": {"gb": 8.87}, "Q6_K": {"gb": 6.95}, "Q5_K_M": {"gb": 6.13}, "Q4_K_M": {"gb": 5.29}, "Q3_K_M": {"gb": 4.35}, "IQ2_M": {"gb": 3.4}}, "rank": 3, "alt_for": ["gemma-4-12b"], "alt_tag": "Faster", "desc": "Fast, and strong at multi-step agent tasks. Weaker at one-shot code. Reads images."},
    {"id": "gemma-4-12b", "name": "Gemma 4 12B", "license": "Apache-2.0", "commercial_ok": true, "repo": "unsloth/gemma-4-12b-it-GGUF", "params": 12.0, "sizeParams": 10.0, "moe": false, "vision": true, "lora": false, "mmprojGB": 0.16, "kv_type": "f16", "kvKB": 16, "kv": {"kvBytesPerToken": 16384, "swaBytesPerToken": 655360, "swaWindow": 1024}, "files": {"Q8_0": {"gb": 11.8}, "Q6_K": {"gb": 9.11}, "Q5_K_M": {"gb": 7.84}, "Q4_K_M": {"gb": 6.63}, "Q3_K_M": {"gb": 5.3}, "IQ2_M": {"gb": 3.92}}, "rank": 4, "prefer_over": ["qwen3.5-9b"], "alt_for": ["qwen3.5-9b"], "alt_tag": "Better answers, slower", "desc": "The best answers at 16 GB, but the slowest model here because it is dense. Reads images."},
    {"id": "gemma-4-26b-a4b", "name": "Gemma 4 26B-A4B", "license": "Apache-2.0", "commercial_ok": true, "repo": "unsloth/gemma-4-26B-A4B-it-GGUF", "params": 26, "sizeParams": 26.0, "moe": true, "vision": true, "lora": false, "mmprojGB": 1.11, "kv_type": "f16", "kvKB": 20, "kv": {"kvBytesPerToken": 20480, "swaBytesPerToken": 409600, "swaWindow": 1024, "moe": {"experts": 128, "used": 8, "expertFrac": 0.8784, "moeLayers": 30, "leadingDense": 0}}, "files": {"Q8_0": {"gb": 25.02}, "Q6_K": {"gb": 21.58}, "Q5_K_M": {"gb": 19.7}, "Q4_K_M": {"gb": 15.78}, "Q3_K_M": {"gb": 11.85}, "IQ2_M": {"gb": 9.33}}, "rank": 2, "desc": "A mixture of experts, close to Qwen4 35B at about half the memory. Reads images."},
    {"id": "qwen4-35b-a3b", "name": "Qwen4 35B-A3B", "license": "unknown", "commercial_ok": false, "repo": "Qwen/Qwen4-35B-A3B-GGUF", "params": 35, "sizeParams": 55.4, "moe": true, "vision": true, "lora": true, "kvKB": 20, "kv": {"kvBytesPerToken": 20480, "swaBytesPerToken": 0, "swaWindow": 0, "moe": {"experts": 256, "used": 8, "expertFrac": 0.555, "moeLayers": 41, "leadingDense": 0}}, "rank": 1, "desc": "A mixture of experts, so it's quick for its size. Reads images."},
  ];
  let QUANTS = [
    { q: "Q8_0", bpw: 8.5, qual: "Same as the original" }, { q: "Q6_K", bpw: 6.6, qual: "No difference you'd notice" },
    { q: "Q5_K_M", bpw: 5.7, qual: "Very close" }, { q: "Q4_K_M", bpw: 4.85, qual: "Close, the usual choice" },
    { q: "Q3_K_M", bpw: 3.9, qual: "Noticeably weaker" }, { q: "IQ2_M", bpw: 2.7, qual: "Last resort" },
  ];
  // The server never plans less than 8K per chat (setup_plan.MIN_CHAT_CTX_K); Customize offers it too, so a computer
  // with 8 GB has a context that fits. The catalog's list starts at 16K, so 8K is always added to it.
  const MIN_CTX_K = 8;
  let CTX = [MIN_CTX_K, 16, 32, 64, 128, 256, 512];
  let IMAGE_MODELS = [
    { id: "wai", name: "WAI-Illustrious v17", base: "SDXL", license: "unknown", commercial_ok: false, desc: "Anime and illustration. Prompted with Danbooru tags. Can produce adult images.",
      none: "Not set up automatically on a Mac yet. You can add it by hand: see the image generation guide.",
      variants: { cuda: { engine: "comfy", label: "ComfyUI, fp16", dl: 7.3, peak: 8.5 },
        rocm: { engine: "comfy", label: "ComfyUI, fp16", dl: 7.3, peak: 8.5 }, cpu: { engine: "comfy", label: "ComfyUI on the processor", dl: 7.3, peak: 9, slow: true } } },
    { id: "flux2", name: "FLUX.2 klein 9B", base: "FLUX.2", gated: true, page: "https://huggingface.co/black-forest-labs/FLUX.2-klein-9B",
      license: "FLUX Non-Commercial License", commercial_ok: false, terms: "It doesn't allow commercial use.",
      desc: "Photos, illustration and lettering. Prompted in plain sentences.",
      variants: { mac: { engine: "drawthings", label: "Draw Things, 6-bit", dl: 15.8, peak: 10 }, cuda: { engine: "comfy", label: "ComfyUI, fp8", dl: 18.4, peak: 12.5, hf_repo: "black-forest-labs/FLUX.2-klein-9b-fp8" },
        rocm: { engine: "comfy", label: "ComfyUI, fp8", dl: 18.4, peak: 12.5, hf_repo: "black-forest-labs/FLUX.2-klein-9b-fp8" } }, none: "Too slow without a GPU." },
    { id: "krea2", name: "Krea 2 Turbo", base: "Krea 2", gated: true, page: "https://huggingface.co/krea/Krea-2-Turbo",
      license: "Krea 2 Community License", commercial_ok: false, terms: "It makes whoever runs it responsible for filtering content.",
      desc: "Photoreal people and scenes. Prompted in plain sentences.",
      variants: { mac: { engine: "drawthings", label: "Draw Things, 4-bit", dl: 12.4, peak: 2 } }, none: "Runs on Apple Silicon only, for now." },
  ];
  let OMLX = null; // catalog "omlx" (source null until the Shiel fork of oMLX is published)
  let INFERENCE_ENGINES = {
    "llama-cuda": { support: "supported", name: "llama.cpp (CUDA 12)", family: "llama", backend: "cuda", accel: "cuda", mb: 612, desc: "Universal GGUF engine with bundled CUDA 12 runtime." },
    "llama-cuda13": { support: "supported", name: "llama.cpp (CUDA 13)", family: "llama", backend: "cuda", accel: "cuda", mb: 640, desc: "Universal GGUF engine with bundled CUDA 13 runtime." },
    "llama-vulkan": { support: "supported", name: "llama.cpp (Vulkan)", family: "llama", backend: "vulkan", accel: "rocm", mb: 41, desc: "GGUF engine using Mesa RADV Vulkan cooperative matrices." },
    "llama-rocm": { support: "experimental", name: "llama.cpp (ROCm/HIP)", family: "llama", backend: "rocm", accel: "rocm", mb: 140, desc: "GGUF engine using AMD ROCm/HIP (with bundled user-space ROCm libs when needed)." },
    strata: { support: "experimental", name: "Strata", family: "strata", backend: "cuda", accel: "cuda", models: ["qwen4-35b-a3b"], mb: 700, desc: "High-throughput MoE engine with bundled CUDA runtime and tiered expert caching." },
    basalt: { support: "experimental", name: "Basalt", family: "basalt", backend: "cuda", accel: "cuda", models: ["qwen4-35b-a3b"], mb: 115, desc: "Blackwell-optimized (RTX 50-series / DGX Spark) CUDA 13 engine with speculative drafting." },
    "radiance-rocm": { support: "experimental", name: "Radiance (ROCm)", family: "radiance", backend: "rocm", accel: "rocm", models: ["qwen4-35b-a3b", "qwen3-30b-a3b", "gemma3-27b", "qwen3-8b", "qwen3-4b"], mb: 950, desc: "Native AMD C++/HIP engine with bundled ROCm runtime." },
    "radiance-vulkan": { support: "experimental", name: "Radiance (Vulkan)", family: "radiance", backend: "vulkan", accel: "rocm", models: ["qwen4-35b-a3b", "qwen3-30b-a3b", "gemma3-27b", "qwen3-8b", "qwen3-4b"], mb: 950, desc: "Radiance Vulkan backend (benchmarked alongside ROCm)." },
  };

  const STEPS = [
    { id: "machine", title: "This computer" }, { id: "access", title: "Who can use it" }, { id: "chat", title: "Chat model" },
    { id: "images", title: "Images" }, { id: "extras", title: "Extras" }, { id: "review", title: "Review and install" }, { id: "done", title: "Done" },
  ];

  // ------------------------------------------------------------------ mode & state
  let LIVE = false;
  let CURRENT_ACCESS = null;   // setup state "currentAccess": who can use an install that already exists
  let CAN_BROWSE = false;   // the setup service can show the OS file chooser (this browser is on the computer)
  let EMBEDDED = false;
  // True when this page was opened from another computer than the one running setup (a headless server).
  const viewedRemotely = () => !["localhost", "127.0.0.1", "[::1]", "::1", ""].includes(location.hostname);
  let LIVE_EXPRESS = null;
  let LIVE_EXPRESS_OLLAMA = null;
  let LIVE_TIERS = null;    // setup state "expressTiers": speed choices for Express (absent on older servers)
  let SSE = null;
  let S;
  // Simple / Technical detail level, shared with the other Shiel pages
  const VIEW_KEY = "shiel.view";
  let TECH = false;
  const readView = () => { try { return localStorage.getItem(VIEW_KEY) === "technical"; } catch (_) { return false; } };
  TECH = readView();
  function setView(tech, save = true) {
    TECH = !!tech;
    if (save) { try { localStorage.setItem(VIEW_KEY, TECH ? "technical" : "simple"); } catch (_) {} }
    document.querySelectorAll("#viewToggle button").forEach((b) => b.setAttribute("aria-pressed", String((b.dataset.view === "technical") === TECH)));
    if (S) render();
  }
  const WAIT_TIPS = [
    "Attach a photo or a file to a message, then ask about it.",
    "Answers has three settings: Fast, Balanced and Quality. Pick Quality for harder questions.",
    "Chats are saved on this computer. Web search, when on, sends search words to the web.",
    "Web search is optional. You can turn it on or off for any message.",
    "You can set up picture making later, whenever you want.",
  ];
  const M = () => MACHINES[S.machine];
  // Only say a session is sandboxed where it is: on a Mac, or on Linux after setup's own check passed.
  function sandboxWord() {
    const os = M().osKind;
    if (os === "mac") return ", sandboxed per session";
    if (os === "linux") return S.sandbox === "ok" ? ", sandboxed per session" : S.sandbox ? ", not sandboxed" : "";
    return ", not sandboxed";
  }
  function sandboxNote() {
    const os = M().osKind;
    return os === "mac" ? "Sessions run in the macOS sandbox."
      : os === "linux" ? "Sessions are sandboxed once bubblewrap works; setup checks this." : "Sessions are not sandboxed on this system.";
  }
  const APPARMOR_FIX = `sudo tee /etc/apparmor.d/bwrap >/dev/null <<'EOF'
abi <abi/4.0>,
include <tunables/global>

profile bwrap /usr/bin/bwrap flags=(unconfined) {
  userns,
  include if exists <local/bwrap>
}
EOF
sudo systemctl reload apparmor`;
  function sandboxHelp(state) {
    const cmd = (text) => `<pre class="done-cmd"><code>${esc(text)}</code></pre>`;
    return `<div class="done-sandbox"><p class="group-hint"><b>Code mode is not sandboxed yet.</b> Until it is, sessions run in Manual mode only.
      ${state === "missing" ? "Install bubblewrap:" : "Bubblewrap is installed but can't start. On Ubuntu 24.04, allow it in AppArmor:"}</p>
      ${state === "missing" ? cmd("sudo apt install bubblewrap") + '<p class="group-hint">On Ubuntu 24.04, also allow it in AppArmor:</p>' : ""}${cmd(APPARMOR_FIX)}
      <p class="group-hint">No restart is needed: start a new Code session and check that it no longer says Not sandboxed.</p></div>`;
  }

  function fresh(machine) {
    const mc = MACHINES[machine], d = mc.defaults;
    const oTags = mc.ollamaTags || [];
    S = {
      machine, step: 0, maxStep: 0, fixed: new Set(), checking: "", openHowto: new Set(), reveal: null,
      access: defaultAccess(), cfUrl: "", cfDomain: "", cfAud: "", cfAdmin: "", cfTested: false, cfMsg: "", cfErr: "",
      backend: "managed", engine: "auto", autoBench: mc.osKind === "linux" && (mc.accel === "cuda" || mc.accel === "rocm"),
      benchProfile: "balanced", radianceVulkan: false, engineUse: {},
      model: d.model, quant: null, quantTouched: false, ctx: d.ctx, parallel: d.parallel, vision: !!CHAT_MODELS.find((x) => x.id === d.model)?.vision, lora: false,
      customRepo: "", customTested: false, customMsg: "", customErr: "", customModel: null, useLocal: true,
      ollamaTag: oTags[0]?.tag || "", serverUrl: "", serverKey: "", serverModel: "", serverTested: false, serverMsg: "", serverErr: "",
      wantImages: d.images.length > 0, images: new Set(d.images), comfy: d.comfy || "install",
      dt: mc.has.drawthings ? "existing" : "install", dtPath: mc.details?.drawthings_bin || "", dtPathTested: false, dtMsg: "", dtErr: "", dtLoras: false,
      comfyDir: mc.details?.comfy_dir || "", comfyDirTested: false, comfyDirMsg: "", comfyDirErr: "",
      comfyUrl: "", comfyTested: false, comfyMsg: "", comfyErr: "", licenses: new Set(), hfToken: "",
      code: false, codeHarness: "native",
      customAgentId: "my-agent", customAgentLabel: "My Coding Agent", customAgentCmd: "", customAgentArgs: "--acp",
      search: "builtin", searchTouched: false, braveKey: "", searxUrl: "", api: false, autostart: true,
      install: null, accessUrl: "http://127.0.0.1:8090", installErr: "",
      // novice path: Express is the default; "custom" turns on the technical views and the side panel
      express: false, custom: false, tier: "", showDetails: null, autoDone: 0, fails: {}, copied: false, checkingAgain: false,
      accessKnown: false, rate: null, diskErr: false, tipI: 0,
    };
    fitContext(d.ctx, d.parallel);
    S.quant = recommend();
  }

  // An existing install's address and sign-in (live setup only). "keep" leaves them as they are.
  const currentAccess = () => (LIVE ? CURRENT_ACCESS : null);
  const defaultAccess = () => (currentAccess() ? "keep" : "local");
  const effectiveAccess = () => (S.access === "keep" ? currentAccess()?.mode || "local" : S.access);
  const currentAccessText = () => {
    const c = currentAccess() || {};
    const how = { cloudflare: `Cloudflare Access${c.cfDomain ? `, ${c.cfDomain}` : ""}`, tailscale: "My Tailscale network", builtin: "Sign-in with Shiel accounts", local: "Only this computer" }[c.mode] || "Only this computer";
    return c.url ? `${how}, at ${c.url}` : how;
  };

  function applyChoices(c) {
    if (!c || typeof c !== "object") return;
    const keys = ["access", "cfUrl", "cfDomain", "cfAud", "cfAdmin", "backend", "engine", "autoBench", "benchProfile", "radianceVulkan", "engineUse",
      "model", "quant", "ctx", "parallel", "vision", "lora",
      "ollamaTag", "serverUrl", "serverKey", "serverModel", "wantImages", "comfy", "dt", "dtPath", "dtLoras",
      "comfyDir", "comfyUrl", "hfToken", "code", "codeHarness",
      "customAgentId", "customAgentLabel", "customAgentCmd", "customAgentArgs",
      "search", "braveKey", "searxUrl", "api", "autostart", "useLocal", "cpuOnly"];
    for (const k of keys) {
      if (k in c && c[k] !== undefined) S[k] = c[k];
    }
    if (Array.isArray(c.images)) S.images = new Set(c.images);
    if (Array.isArray(c.licenses)) S.licenses = new Set(c.licenses);
    if (!S.quant) S.quant = recommend();
  }

  // Customize ("Choose options myself") opens on the Express plan's choices, which the server already checked against
  // this computer's memory, instead of the catalog defaults (which may not fit an 8 GB machine).
  function startFromExpress() {
    const c = LIVE && LIVE_EXPRESS ? LIVE_EXPRESS.choices : null;
    if (!S || !c || c.tooSmall || (c.backend && c.backend !== "managed")) return;
    const pick = {};
    for (const k of ["model", "quant", "ctx", "parallel", "vision", "lora", "wantImages", "images", "cpuOnly"]) if (k in c) pick[k] = c[k];
    applyChoices(pick);
  }

  function exportChoices() {
    return {
      access: S.access, cfUrl: S.cfUrl, cfDomain: S.cfDomain, cfAud: S.cfAud, cfAdmin: S.cfAdmin,
      backend: S.backend, engine: S.engine, autoBench: S.autoBench, benchProfile: S.benchProfile, radianceVulkan: S.radianceVulkan, engineUse: { ...(S.engineUse || {}) },
      model: S.model, quant: S.quant, ctx: S.ctx, parallel: S.parallel, cpuOnly: !!S.cpuOnly, kvType: S.kvType || undefined,
      vision: !!(S.vision && chatModel().vision), lora: S.lora, customModel: S.customModel, useLocal: S.useLocal,
      ollamaTag: S.ollamaTag, serverUrl: S.serverUrl, serverKey: S.serverKey, serverModel: S.serverModel,
      wantImages: S.wantImages, images: Array.from(S.images).filter((id) => IMAGE_MODELS.some((im) => im.id === id && variant(im))), comfy: S.comfy,
      dt: S.dt, dtPath: S.dtPath, dtLoras: S.dtLoras,
      comfyDir: S.comfyDir, comfyUrl: S.comfyUrl, hfToken: S.hfToken, licenses: Array.from(S.licenses),
      code: S.code, codeHarness: S.codeHarness,
      customAgentId: S.customAgentId, customAgentLabel: S.customAgentLabel,
      customAgentCmd: S.customAgentCmd, customAgentArgs: S.customAgentArgs,
      search: S.search, braveKey: S.braveKey, searxUrl: S.searxUrl,
      api: S.api, autostart: S.autostart,
    };
  }

  // ------------------------------------------------------------------ memory fit
  const chatModel = () => {
    if (S.model === "custom" && S.customModel) return S.customModel;
    return CHAT_MODELS.find((m) => m.id === S.model) || CHAT_MODELS[0];
  };
  // The wizard's model list: small to large, without legacy entries (kept only so existing installs and
  // engines that run them still resolve).
  const listedModels = () => CHAT_MODELS.filter((m) => !m.legacy);
  const smallestModel = () => listedModels().reduce((a, b) => (b.params < a.params ? b : a));
  // What Express would install (the server fitted it to this computer), else this computer's default.
  const recommendedModel = () => {
    const c = LIVE && LIVE_EXPRESS?.choices;
    return c && c.backend === "managed" && !c.tooSmall && c.model ? c.model : M().defaults.model;
  };
  const ollamaTags = () => M().ollamaTags || [];
  const has = (k) => !!M().has[k] || S.fixed.has(k);
  const hasRocm = () => M().accel !== "rocm" || has("rocm");
  const variant = (im) => (im.variants || im.v || {})[M().accel] || null;
  const selectedImages = () => (S.wantImages ? IMAGE_MODELS.filter((im) => S.images.has(im.id) && variant(im)) : []);
  const usesComfy = () => selectedImages().some((im) => variant(im).engine === "comfy");
  const usesDt = () => selectedImages().some((im) => variant(im).engine === "drawthings");
  const needsHf = (im) => im.gated && variant(im).engine !== "drawthings";
  const imagePeak = () => Math.max(0, ...selectedImages().map((im) => variant(im).peak));
  const loraOn = () => S.backend === "managed" && S.lora && chatModel().lora;
  function engineModelPlan(family, m) {
    if (!family || family === "llama" || !m) return { family: "llama", format: "gguf", strategy: "gguf", includes_vision: false, gb: 0 };
    const ef = m.engine_formats?.[family];
    const fmt = { strata: "strata", basalt: "basalt", radiance: "rad" }[family] || "gguf";
    if (!ef) return { family, format: fmt, strategy: "convert_gguf", includes_vision: family === "basalt" || family === "radiance", gb: 0, label: `Convert GGUF to .${fmt}` };
    const mc = M(), pools = mc.pools || [];
    const vram = pools.find((p) => p.id === "vram")?.gb || 0;
    const ram = pools.find((p) => p.id === "ram")?.gb || 0;
    const main = pools.find((p) => p.id === "main")?.gb || 0;
    const totalMem = main > 0 ? main : (vram + ram);
    const wantVision = !!(S.vision && m.vision);
    for (const pack of ef.packs || []) {
      const extraGb = (wantVision && ef.vision_file && !ef.includes_vision ? (ef.vision_gb || 0) : 0) + (ef.mtp_file ? (ef.mtp_gb || 0) : 0);
      const gb = (pack.gb || 0) + extraGb;
      if (vram > 0 && (pack.min_vram_gb || 0) > vram) continue;
      if (totalMem > 0 && (pack.min_total_mem_gb || 0) > totalMem) continue;
      if (mc.disk > 0 && gb > Math.max(0, mc.disk - 5)) continue;
      return { family, format: ef.format || fmt, strategy: "native_download", repo: ef.repo, label: pack.label || `${family} native pack`, includes_vision: !!(ef.includes_vision || ef.vision_file), gb };
    }
    return { family, format: ef.format || fmt, strategy: "convert_gguf", includes_vision: !!ef.includes_vision, gb: 0, label: `Convert GGUF to .${ef.format || fmt}` };
  }
  // oMLX (macOS, Apple Silicon) runs a model that has an MLX build, when an oMLX works here or setup can get one.
  // This mirrors setup_plan.omlx_decision for the preview; the server decides again when it builds the plan
  // (it also checks that the build fits in memory).
  function omlxState() {
    const mc = M(), m = chatModel(), none = { use: false, offer: false };
    if (!LIVE || mc.osKind !== "mac" || mc.arch !== "arm64" || S.backend !== "managed" || S.model === "custom") return none;
    const mlx = m.mlx && /^[\w.-]+\/[\w.-]+$/.test(m.mlx.repo || "") && Number(m.mlx.gb) > 0 ? m.mlx : null;
    if (!mlx) return none;
    const found = mc.omlx && mc.omlx.found && mc.omlx.ok ? mc.omlx : null;
    const src = OMLX && OMLX.source && (OMLX.source.url || OMLX.source.repo) ? OMLX.source : null;
    if (!found && !src) return none;
    const offer = true;
    if (String(S.engine || "auto").toLowerCase().startsWith("llama")) return { use: false, offer, mlx };
    if (S.vision && m.vision && !mlx.vision) return { use: false, offer, mlx };
    const ad = m.lora_adapter;
    if (S.lora && m.lora && ad && !(String(ad.file || "").toLowerCase().endsWith(".gguf") || ad.gguf?.architecture)) return { use: false, offer, mlx };
    return { use: true, offer, mlx, found, src };
  }
  function eligibleEngines() {
    const mc = M();
    if (mc.osKind !== "linux" || (mc.accel !== "cuda" && mc.accel !== "rocm")) return [];
    const gpu = mc.gpuInfo || {}, mid = chatModel().id, out = [];
    const filterLora = loraOn() && (!S.engine || S.engine === "auto");
    const push = (id) => { if (INFERENCE_ENGINES[id]) out.push({ id, ...INFERENCE_ENGINES[id] }); };
    if (mc.accel === "cuda") {
      const cuda13 = !!gpu.supports_cuda13 || (gpu.driver_major || 0) >= 580;
      const blackwell = !!gpu.is_blackwell || (gpu.compute_cap != null && gpu.compute_cap >= 12.0);
      push(cuda13 ? "llama-cuda13" : "llama-cuda");
      if (!filterLora && (!INFERENCE_ENGINES.strata?.models || INFERENCE_ENGINES.strata.models.includes(mid))) push("strata");
      if (!filterLora && blackwell && cuda13 && (!INFERENCE_ENGINES.basalt?.models || INFERENCE_ENGINES.basalt.models.includes(mid))) push("basalt");
      return out;
    }
    push("llama-vulkan");
    if (gpu.kfd_ok !== false || has("rocm")) push("llama-rocm");
    if (has("docker") && (!INFERENCE_ENGINES["radiance-rocm"]?.models || INFERENCE_ENGINES["radiance-rocm"].models.includes(mid))) {
      push("radiance-rocm");
      if (S.radianceVulkan) push("radiance-vulkan");
    }
    return out;
  }
  // ---- engines already installed on this computer (probe.foundEngines, checked by engine_scan.py on the server).
  // Mirrors setup_plan.build_plan: a usable one replaces the download of the same family and backend, a pinned one
  // is used alone, an excluded one is ignored.
  const foundEngines = () => { try { return (S && M() && Array.isArray(M().foundEngines)) ? M().foundEngines : []; } catch (_) { return []; } };
  const engineUseOf = (id) => { const v = S && S.engineUse && S.engineUse[id]; return v === "pin" || v === "exclude" ? v : "auto"; };
  const foundUsable = () => foundEngines().filter((f) => f.ok && engineUseOf(f.id) !== "exclude")
    .sort((a, b) => (engineUseOf(b.id) === "pin") - (engineUseOf(a.id) === "pin") || (b.build || 0) - (a.build || 0));
  const targetBackend = (t) => { t = String(t || "").toLowerCase(); return t.startsWith("mac") ? "metal" : ["cuda", "rocm", "vulkan"].find((b) => t.includes(b)) || "cpu"; };
  const foundCandidate = (f, replaces) => ({ ...(replaces || {}), id: f.id, name: f.name, family: f.family, backend: f.backend, mb: 0,
    desc: f.note || "", source: "found", path: f.path, build: f.build, replaces: replaces ? replaces.id : undefined });
  function mergeFound(cands) {
    const out = cands.slice(), used = [];
    for (const f of foundUsable()) {
      if (f.family !== "llama" && f.family !== "radiance") continue;
      const i = out.findIndex((c) => c.family === f.family && c.backend === f.backend && c.source !== "found");
      if (i < 0 || out.some((c) => c.source === "found" && c.family === f.family && c.backend === f.backend)) continue;
      out[i] = foundCandidate(f, out[i]); used.push(f);
    }
    let pin = used.find((f) => engineUseOf(f.id) === "pin");
    if (pin) return { cands: out, pin: out.find((c) => c.id === pin.id) };
    // a pinned build that replaced nothing still means "use this one"
    pin = foundUsable().find((f) => f.family === "llama" && engineUseOf(f.id) === "pin");
    if (pin) { const c = foundCandidate(pin); out.unshift(c); return { cands: out, pin: c }; }
    return { cands: out, pin: null };
  }
  // The found llama.cpp that stands in for the llama.cpp download on a computer that doesn't benchmark.
  function foundLlamaPick() {
    const want = S.cpuOnly ? "cpu" : targetBackend(M().llamaTarget);
    return foundUsable().find((f) => f.family === "llama" && (engineUseOf(f.id) === "pin" || f.backend === want)) || null;
  }
  // The found engine this setup will run in place of a download, if any: the plan's own list, then the single llama.cpp
  // that stands in for the download, then (live) the server's Express plan. Safe to call before S exists.
  function foundInUse() {
    try {
      if (!S || !M()) return null;
      const sel = selectedEngines();
      const hit = sel.list.find((e) => e.source === "found");
      if (hit) return hit;
      if (sel.list.length) return null;
      return foundLlamaPick() || (LIVE && LIVE_EXPRESS?.plan?.found_engine) || null;
    } catch (_) { return null; }
  }
  const foundLine = (f, benchmarked) => `${benchmarked ? "Tests" : "Uses"} the ${f.family === "llama" ? "llama.cpp" : f.family[0].toUpperCase() + f.family.slice(1)} already on this computer (${f.dir ? shortHome(f.dir) : f.path}${f.build ? `, build ${f.build}` : ""})`;
  const shortHome = (p) => String(p || "").replace(/^\/(?:Users|home)\/[^/]+/, "~");
  function selectedEngines() {
    const raw = eligibleEngines();
    const { cands, pin } = mergeFound(raw);
    if (pin) return { list: [pin], autoBench: false };
    if (!cands.length) return { list: [], autoBench: false };
    if (S.engine && S.engine !== "auto") {
      const hit = cands.find((e) => e.id === S.engine || e.replaces === S.engine);
      return { list: hit ? [hit] : cands.slice(0, 1), autoBench: false };
    }
    if (S.autoBench && cands.length >= 2) return { list: cands, autoBench: true };
    return { list: cands.slice(0, 1), autoBench: false };
  }

  // ------------------------------------------------------------------ GGUF files already on this computer
  // Mirrors setup_plan.match_local_gguf: the probe lists them as M().localGguf (missing -> none).
  const QUANT_NAMES = ["IQ1_S", "IQ1_M", "IQ2_XXS", "IQ2_XS", "IQ2_S", "IQ2_M", "IQ3_XXS", "IQ3_XS", "IQ3_S", "IQ3_M",
    "IQ4_XS", "IQ4_NL", "Q2_K", "Q2_K_L", "Q3_K_S", "Q3_K_M", "Q3_K_L", "Q3_K_XL", "Q4_0", "Q4_1",
    "Q4_K_S", "Q4_K_M", "Q4_K_L", "Q4_K_XL", "Q5_0", "Q5_1", "Q5_K_S", "Q5_K_M", "Q5_K_L",
    "Q6_K", "Q6_K_L", "Q8_0", "F16", "BF16", "F32"].sort((a, b) => b.length - a.length);
  const norm = (x) => String(x || "").toLowerCase().replace(/[^a-z0-9]/g, "");
  const baseName = (x) => String(x || "").split(/[\\/]/).pop();
  function quantFromName(name) {
    const b = baseName(name);
    for (const q of QUANT_NAMES) {
      const rx = new RegExp(`(?:^|[-_.:])${q.replace(/_/g, "[_-]?")}(?:[-_.]|$)`, "i");
      if (rx.test(b)) return q;
    }
    return "";
  }
  const repoStem = (r) => norm(String(r || "").replace(/\/+$/, "").split("/").pop().replace(/[-_.]?gguf$/i, ""));
  const localGguf = () => (Array.isArray(M().localGguf) ? M().localGguf : []).filter((e) => e && e.path);
  const entryQuant = (e) => String(e.quant || "").toUpperCase() || quantFromName(e.file || e.path) || quantFromName(e.name);
  const SRC_LABEL = { ollama: "Ollama", lmstudio: "LM Studio", hf: "Hugging Face cache", local: "this computer" };
  const GiB = 1024 ** 3;

  function matchLocal(m, q) {
    q = String(q || "").toUpperCase();
    if (!m) return null;
    if (m.localPath) return !m.localQuant || m.localQuant.toUpperCase() === q
      ? { path: m.localPath, name: m.name, sizeBytes: m.localBytes || 0, source: "local", how: "picked", mmproj: null } : null;
    const entries = localGguf();
    if (!entries.length) return null;
    const repos = new Set([m.repo, ...(m.fallback_repos || [])].filter(Boolean).map((r) => r.toLowerCase()));
    const fi = (m.files || {})[q] || {};
    const wantFiles = new Set((fi.files || []).map((f) => baseName(f.path).toLowerCase()));
    const wantBytes = fi.bytes || (fi.gb ? fi.gb * GiB : 0);
    const stems = [...repos].map(repoStem).filter(Boolean);
    const sizeOk = (e, tol) => (!e.sizeBytes || !wantBytes ? null : Math.abs(e.sizeBytes - wantBytes) <= tol * wantBytes);
    let best = null;
    for (const e of entries) {
      if (e.isMmproj) continue;
      const eq = entryQuant(e), fname = baseName(e.file || e.path).toLowerCase(), src = e.source || "";
      let rank = -1;
      if (e.repo && repos.has(String(e.repo).toLowerCase()) && eq === q) rank = 0;
      else if (fname && wantFiles.has(fname) && sizeOk(e, 0.001) !== false) rank = 1;
      else if (src !== "ollama" && fname.endsWith(".gguf") && eq === q && stems.some((st) => norm(fname).includes(st)) && sizeOk(e, 0.02) !== false) rank = 2;
      else if (src === "ollama" && stems.length) {
        const [fam, tag0 = ""] = String(e.name || "").split(":");
        const famN = norm(fam), tagN = norm(tag0.replace(/[-_](instruct|it|chat|q\d.*|iq\d.*|f16|bf16|fp16)$/i, ""));
        const nameOk = famN && stems.some((st) => st.startsWith(famN) && (!tagN || st.slice(famN.length).startsWith(tagN)));
        const sok = sizeOk(e, 0.03);
        if (nameOk && ((eq && eq === q && sok !== false) || (!eq && sok))) rank = 3;
      }
      if (rank >= 0 && (!best || rank < best.rank)) best = { rank, e };
    }
    if (!best) return null;
    const e = best.e, dir = String(e.path).replace(/[\\/][^\\/]*$/, "");
    const mm = entries.find((x) => x.isMmproj && ((e.repo && x.repo === e.repo) || String(x.path).replace(/[\\/][^\\/]*$/, "") === dir));
    return { path: e.path, name: e.name, sizeBytes: e.sizeBytes || 0, source: e.source || "", how: ["repo", "file", "name", "ollama"][best.rank],
      mmproj: mm ? { path: mm.path, sizeBytes: mm.sizeBytes || 0 } : null };
  }
  const localFor = (q) => (S.backend === "managed" && S.useLocal ? matchLocal(chatModel(), q) : null);

  // KV cache + compute buffer, mirrors setup_plan.kv_cache_gb. With exact facts (catalog "kv", or a
  // custom repo's GGUF header): f16 K+V bytes per token for the -c tokens llama-server allocates
  // (context per chat x chats at once, mirrors setup_plan.llama_ctx_tokens); sliding-window layers
  // only hold window x chats + one batch.
  const ctxTokens = () => S.ctx * 1024 * S.parallel;
  // KV cache type (llama-server -ctk/-ctv); mirrors setup_plan.DEFAULT_KV_TYPE / KV_TYPE_BYTES; a model's catalog kv_type (Gemma 4: f16) beats the default, the user's kvType beats both.
  const KV_TYPE_BYTES = { f32: 4, f16: 2, bf16: 2, q8_0: 34 / 32, q5_1: 24 / 32, q5_0: 22 / 32, q4_1: 20 / 32, q4_0: 18 / 32, iq4_nl: 18 / 32 };
  const kvTypeFactor = (t) => (KV_TYPE_BYTES[String(t || "").toLowerCase()] ?? 2) / 2;
  function kvGb(m) {
    const f = kvTypeFactor(S.kvType || m.kv_type || "q8_0");
    const g = m.gguf || m.kv;
    if (g && g.kvBytesPerToken != null) {
      const t = ctxTokens();
      let b = t * (g.kvBytesPerToken || 0);
      if (g.swaBytesPerToken) b += (g.swaWindow ? Math.min(t, g.swaWindow * S.parallel + 512) : t) * g.swaBytesPerToken;
      return b * f / GiB + 1.2;
    }
    return S.ctx * S.parallel * (m.kvKB || 64) / 1024 * f + 1.2;
  }
  // Exact MoE split (mirrors setup_plan.moe_split): dense weights on the GPU, whole expert layers to RAM.
  function moeSplit(m, w, budget) {
    const moe = (m.gguf || m.kv)?.moe;
    if (!moe || !moe.expertFrac || !moe.moeLayers) return null;
    const dense = w * (1 - moe.expertFrac), per = w * moe.expertFrac / moe.moeLayers, room = budget - dense - 0.5;
    const k = per > 0 && room > 0 ? Math.max(0, Math.min(moe.moeLayers, Math.floor(room / per))) : 0;
    return { onGpu: dense + k * per, nCpuMoe: (moe.leadingDense || 0) + moe.moeLayers - k };
  }

  function llmParts(q) {
    const m = chatModel(), Q = QUANTS.find((x) => x.q === q) || QUANTS[3], local = localFor(q);
    let file = local?.sizeBytes ? local.sizeBytes / GiB : (m.files && m.files[q]?.gb) ? m.files[q].gb : ((m.sizeParams || m.params) * Q.bpw / 8);
    let w = file;
    if (S.vision && m.vision) w += m.mmprojGB || 0.9;
    if (S.lora && m.lora) w += m.lora_adapter?.gb || 0.35;
    return { w, file, ctx: kvGb(m), local };
  }

  function layout(q = S.quant, withImages = true) {
    const pools = M().pools.map((p) => ({ ...p, segs: [{ k: "sys", gb: p.sys }], used: p.sys }));
    const add = (p, k, gb) => { if (p && gb > 0) { p.segs.push({ k, gb }); p.used += gb; } };
    const gpu = pools.find((p) => p.id === "vram"), ram = pools.find((p) => p.id === "ram");
    const main = pools.find((p) => p.id === "main") || (!gpu ? ram : null);
    let mode = "ok", imgWhere = null;
    if (S.backend === "managed") {
      const { w, ctx } = llmParts(q);
      if (main) { add(main, "weights", w); add(main, "kv", ctx); }
      else if (w + ctx <= gpu.gb - gpu.sys) { add(gpu, "weights", w); add(gpu, "kv", ctx); }
      else {
        const split = chatModel().moe ? moeSplit(chatModel(), w, gpu.gb - gpu.sys - ctx) : null;
        const onGpu = split ? split.onGpu : chatModel().moe ? w * 0.12 : Math.max(0, gpu.gb - gpu.sys - ctx - 1);
        add(gpu, "weights", onGpu); add(gpu, "kv", ctx); add(ram, "weights", Math.max(0, w - onGpu));
        mode = chatModel().moe ? "offload" : "slow";
      }
    } else if (S.backend === "ollama") {
      const t = ollamaTags().find((x) => x.tag === S.ollamaTag) || { gb: 8 };
      add(main || gpu || ram, "weights", t.gb || 8); add(main || gpu || ram, "kv", 2.5);
    }
    const ip = withImages ? imagePeak() : 0;
    if (ip) {
      if (main) add(main, "img", ip);
      else if (gpu && gpu.gb - gpu.used >= ip) { add(gpu, "img", ip); imgWhere = "gpu"; }
      else { add(ram, "img", ip); imgWhere = "ram"; }
    }
    for (const p of pools) {
      p.free = p.gb - p.used;
      p.state = p.free < 0 ? "no" : p.free < Math.max(1.5, p.gb * 0.1) ? "tight" : "ok";
    }
    return { pools, mode, imgWhere };
  }

  function fitOf(q) {
    const shared = !M().pools.some((p) => p.id === "vram");
    const L = layout(q, shared);
    if (L.pools.some((p) => p.state === "no")) return "no";
    if (L.mode !== "ok") return L.mode;
    return L.pools.some((p) => p.state === "tight") ? "tight" : "ok";
  }
  const FIT_LABEL = { ok: "Fits", tight: "Tight", offload: "Experts in RAM", slow: "Partly on the processor", no: "Too big" };
  const FIT_TAG = { ok: "ok", tight: "signal", offload: "signal", slow: "signal", no: "danger" };

  const isIQuant = (q) => /^IQ/.test(String(q));
  const cpuOnlyNow = () => { try { return !!S && (M().accel === "cpu" || !!S.cpuOnly); } catch (_) { return false; } };
  // The server's Express quant when the current model and settings are exactly the Express plan's, so the badge never
  // disagrees with what Express would install.
  function expressQuant() {
    const c = LIVE && LIVE_EXPRESS ? LIVE_EXPRESS.choices : null;
    if (!S || !c || c.tooSmall || !c.quant || (c.backend && c.backend !== "managed") || S.backend !== "managed") return null;
    const m = chatModel();
    if (S.model !== c.model || S.ctx !== c.ctx || S.parallel !== c.parallel || !!(S.vision && m.vision) !== !!(c.vision && m.vision)) return null;
    return QUANTS.some((x) => x.q === c.quant) ? c.quant : null;
  }
  function recommend() {
    if (S.model === "custom" && S.customModel?.localQuant) return S.customModel.localQuant;
    const ex = expressQuant();
    if (ex && fitOf(ex) !== "no") return ex;
    const st = Object.fromEntries(QUANTS.map((x) => [x.q, fitOf(x.q)]));
    // A good quant that's already on disk and fits beats a download (mirrors setup_plan.recommend_quant).
    const onDisk = QUANTS.slice(0, 4).map((x) => x.q).find((q) => (st[q] === "ok" || st[q] === "tight") && localFor(q));
    if (onDisk) return onDisk;
    const good = QUANTS.slice(0, 4).map((x) => x.q), low = QUANTS.slice(4).map((x) => x.q);
    return good.find((q) => st[q] === "ok") || good.find((q) => st[q] === "tight")
      || ["Q5_K_M", "Q4_K_M"].find((q) => st[q] === "offload")
      || low.find((q) => st[q] === "ok" || st[q] === "tight")
      || good.slice().reverse().find((q) => st[q] !== "no") || QUANTS[QUANTS.length - 1].q;
  }
  function refit() { if (!S.quantTouched) S.quant = recommend(); }

  // Lower the default context, then chats at once, until a good quant fits (mirrors setup_plan.fit_context).
  function fitContext(ctx0, par0) {
    if (S.backend !== "managed") return;
    const sizes = CTX.filter((x) => x <= ctx0).sort((a, b) => b - a);
    const list = sizes.length ? sizes : [Math.min(...CTX)];
    // Keep at least 32K per chat by going to one chat at once before cutting context further.
    const roomy = list.filter((x) => x >= 32), short = list.filter((x) => x < 32), pars = par0 > 1 ? [par0, 1] : [par0];
    const cands = [];
    for (const p of pars) for (const x of (roomy.length ? roomy : list.slice(0, 1))) cands.push([x, p]);
    for (const x of short) for (const p of pars) if (!cands.some(([a, b]) => a === x && b === p)) cands.push([x, p]);
    const good = QUANTS.slice(0, 4).map((x) => x.q);
    let fallback = null, kFallback = null;
    for (const [ctx, par] of cands) {
      S.ctx = ctx; S.parallel = par;
      const q = recommend(), st = fitOf(q);
      if (good.includes(q) && (st === "ok" || st === "offload")) return;
      if (st !== "no") {
        if (!fallback) fallback = [ctx, par];
        if (!kFallback && !isIQuant(q)) kFallback = [ctx, par];
      }
    }
    // On a processor-only computer a K-quant at a smaller context beats an I-quant (mirrors setup_plan.express_choices).
    [S.ctx, S.parallel] = (cpuOnlyNow() && kFallback) || fallback || cands[cands.length - 1];
  }
  // After a model or backend change, re-pick context from this computer's default unless the user set it.
  function refitAll() {
    if (!S.ctxTouched) { const d = M().defaults; fitContext(d.ctx, d.parallel); }
    refit();
  }

  function withState(patch, fn) {
    const saved = {};
    for (const k of Object.keys(patch).concat("quant")) saved[k] = S[k];
    Object.assign(S, patch);
    S.quant = patch.quant || recommend();
    try { return fn(); } finally { Object.assign(S, saved); }
  }
  function rangePlans() {
    const d = M().defaults;
    // The smallest setup: the smallest chat model at the context floor, with the quantization that fits it.
    const low = withState({ backend: "managed", model: smallestModel().id, quant: "Q4_K_M", ctx: MIN_CTX_K, parallel: 1, vision: false, lora: false, wantImages: false, code: false },
      () => { if (fitOf(S.quant) === "no") S.quant = recommend(); return { L: layout(), dl: downloadGb() }; });
    // The setup Express would install when the server sent one (it already fits); otherwise this computer's default,
    // stepped down until it fits.
    const c = LIVE && LIVE_EXPRESS && !LIVE_EXPRESS.choices?.tooSmall ? LIVE_EXPRESS.choices : null;
    const hm = CHAT_MODELS.find((x) => x.id === (c ? c.model : d.model));
    const patch = c
      ? { backend: "managed", model: c.model, quant: c.quant || undefined, ctx: c.ctx, parallel: c.parallel, vision: !!(c.vision && hm?.vision), lora: false,
          wantImages: !!c.wantImages, images: new Set(c.images || []) }
      : { backend: "managed", model: d.model, ctx: d.ctx, parallel: d.parallel, vision: !!hm?.vision, lora: false, wantImages: d.images.length > 0, images: new Set(d.images) };
    const high = withState(patch, () => { if (!c) { fitContext(S.ctx, S.parallel); S.quant = recommend(); } return { L: layout(), dl: downloadGb() }; });
    return { low, high };
  }
  const exact = () => S.maxStep >= 2;

  // ------------------------------------------------------------------ what Install will do
  function actions() {
    const mc = M(), a = [], om = omlxState();
    if (om.use) {
      const m = chatModel();
      a.push(om.found
        ? { id: "omlx", what: "Use the oMLX already on this computer", detail: `${om.found.path}${om.found.version ? `, version ${om.found.version}` : ""}, nothing to download`, gb: 0 }
        : { id: "omlx", what: "Install oMLX", detail: "The Apple Silicon model engine, into Shiel's own engines folder (no admin needed)", gb: (om.src.mb || 0) / 1024 });
      a.push({ id: "model", what: `Download ${m.name} (MLX)`, detail: `From ${om.mlx.repo} on Hugging Face${om.mlx.quant ? `, ${om.mlx.quant}` : ""}`, gb: Number(om.mlx.gb) });
      if (S.lora && m.lora) a.push({ id: "lora", what: "Download & prepare the Unfiltered adapter", detail: "Prepared for your selected engine(s); profiles turn it on per chat", gb: m.lora_adapter?.gb || 0.35 });
      a.push({ id: "key", what: "Create a local model key", detail: "Generated on this computer and kept in ~/.config/shiel/api-key" });
    } else if (S.backend === "managed") {
      const m = chatModel(), p = llmParts(S.quant), engPlan = selectedEngines();
      const famPlans = new Map();
      if (engPlan.list.length) {
        if (mc.accel === "rocm" && !has("rocm") && engPlan.list.some((e) => e.family === "llama" && e.backend === "rocm")) {
          a.push({ id: "rocm-runtime", what: "Bundle ROCm user-space runtime", detail: "Installs pip ROCm libraries into Shiel's private runtime (no sudo)", gb: 0.9 });
        }
        for (const eng of engPlan.list) {
          if (eng.source === "found") a.push({ id: "engine-" + eng.id, what: `Use the ${eng.family === "llama" ? "llama.cpp" : "Radiance"} already on this computer`, detail: `${eng.path}${eng.build ? `, build ${eng.build}` : ""}, nothing to download`, gb: 0 });
          else a.push({ id: "engine-" + eng.id, what: `Bundle ${eng.name}`, detail: eng.desc, gb: (eng.mb || 0) / 1024 });
          if (!famPlans.has(eng.family)) famPlans.set(eng.family, engineModelPlan(eng.family, m));
        }
      } else {
        const fl = foundLlamaPick();
        if (fl) a.push({ id: "llama", what: "Use the llama.cpp already on this computer", detail: `${fl.path}, build ${fl.build}, nothing to download`, gb: 0 });
        else a.push({ id: "llama", what: "Download llama.cpp", detail: `${mc.llama.build} build from ggml-org/llama.cpp`, gb: mc.llama.mb / 1024 });
        famPlans.set("llama", { family: "llama", format: "gguf", strategy: "gguf", includes_vision: false, gb: 0 });
      }
      const needsGguf = [...famPlans.values()].some((fp) => fp.strategy === "gguf" || fp.strategy === "convert_gguf");
      if (needsGguf) {
        if (p.local) a.push({ id: "model", what: `Use your existing ${m.name}, ${S.quant}`, detail: `${p.local.path} (from ${SRC_LABEL[p.local.source] || "this computer"}), nothing to download`, gb: 0 });
        else a.push({ id: "model", what: `Download ${m.name}, ${S.quant}`, detail: `From ${m.repo} on Hugging Face (GGUF)`, gb: p.file });
      }
      for (const [fam, fp] of famPlans.entries()) {
        if (fam === "llama") continue;
        if (fp.strategy === "native_download") {
          a.push({ id: "model-" + fam, what: `Download ${m.name} (${fp.label})`, detail: `Native .${fp.format} format from ${fp.repo} on Hugging Face`, gb: fp.gb });
        } else {
          a.push({ id: "model-" + fam, what: `Convert ${m.name} to .${fp.format}`, detail: `Packs the downloaded GGUF into ${fam}'s native format` });
        }
      }
      if (needsGguf && S.vision && m.vision) a.push(p.local?.mmproj
        ? { id: "mmproj", what: "Use your existing image reader", detail: p.local.mmproj.path, gb: 0 }
        : { id: "mmproj", what: "Download the image reader", detail: "mmproj GGUF, lets the model see pictures you upload", gb: 0.9 });
      if (S.lora && m.lora) a.push({ id: "lora", what: "Download & prepare the Unfiltered adapter", detail: "Prepared for your selected engine(s); profiles turn it on per chat", gb: m.lora_adapter?.gb || 0.35 });
      a.push({ id: "key", what: "Create a local model key", detail: "Generated on this computer and kept in ~/.config/shiel/api-key" });
      if (engPlan.autoBench && engPlan.list.length >= 2) {
        a.push({ id: "bench", what: "Benchmark inference engines & keep fastest", detail: `Measures ${engPlan.list.map((e) => e.name).join(", ")} (${S.benchProfile || "balanced"} profile), keeps the fastest and deletes the rest` });
      }
    } else if (S.backend === "ollama") {
      a.push({ id: "ollama", what: "Connect to Ollama", detail: `Model ${S.ollamaTag} on http://127.0.0.1:11434` });
    } else {
      a.push({ id: "server", what: "Connect to your model server", detail: S.serverUrl || "http://127.0.0.1:8080" });
    }
    if (usesComfy()) {
      if (S.comfy === "install") a.push({ id: "comfy", what: "Install ComfyUI", detail: `In ~/ComfyUI with its own Python environment and ${mc.torch}`, gb: 4.6 });
      else if (S.comfy === "existing") a.push({ id: "comfy", what: "Connect to your ComfyUI", detail: "Port 8188, sharing ~/ComfyUI-Shared/models" });
      else if (S.comfy === "folder") a.push({ id: "comfy", what: "Use your ComfyUI folder", detail: `${S.comfyDir}: Shiel shares its models folder` });
      else a.push({ id: "comfy", what: "Connect to ComfyUI", detail: S.comfyUrl });
    }
    if (usesDt()) {
      if (S.dt === "install") a.push({ id: "dt", what: "Install draw-things-cli", detail: "v26.1128.0 from GitHub releases into ~/.local/bin", gb: 0.28 });
      else a.push({ id: "dt", what: "Use your draw-things-cli", detail: S.dt === "path" ? S.dtPath : (mc.details?.drawthings_bin || "~/.local/bin/draw-things-cli") });
    }
    for (const im of selectedImages()) {
      const v = variant(im);
      if (v.engine === "comfy" && S.comfy === "url") a.push({ id: "img-" + im.id, what: `Put ${im.name} on your ComfyUI computer`, detail: v.label });
      else a.push({ id: "img-" + im.id, what: `Download ${im.name}`, detail: v.engine === "drawthings" ? `${v.label}, via draw-things-cli models ensure` : `${v.label}, into ~/ComfyUI-Shared/models`, gb: v.dl });
    }
    const needsNative = S.code && S.codeHarness === "native";
    const needsClaude = S.code && (S.codeHarness === "claude" || S.codeHarness === "both");
    const needsQwen = S.code && (S.codeHarness === "qwen" || S.codeHarness === "both");
    const needsCustom = S.code && S.codeHarness === "custom";
    const wantsApi = S.api || needsNative || needsClaude;
    if (needsNative) {
      a.push({ id: "native-code", what: "Configure Shiel Code", detail: "Built-in local coding harness pointed at your local model (no extra download)" });
    }
    if (needsClaude) {
      if (has("claude")) {
        a.push({ id: "claude", what: "Configure Claude Code", detail: `Uses existing ${mc.details?.claude_bin || "claude"} as Shiel's default coding harness` });
      } else {
        a.push({ id: "claude", what: "Install Claude Code", detail: "Native Claude Code CLI into ~/.local/bin (no sudo), set as default harness", gb: 0.12 });
      }
    }
    if (needsQwen) {
      if (!has("node") && mc.osKind !== "windows") a.push({ id: "node", what: "Bundle Node.js 22", detail: "Standalone Node.js runtime into ~/.local/share/shiel-app/node (no sudo)", gb: 0.026 });
      a.push({ id: "code", what: "Install Qwen Code", detail: "Into ~/.local/share/qwen-code, pointed at your model", gb: 0.25 });
    }
    if (needsCustom) {
      a.push({ id: "custom-agent", what: `Configure ${S.customAgentLabel || S.customAgentId || "custom agent"}`,
        detail: `Runs ${S.customAgentCmd || "ACP command"} over Agent Client Protocol` });
    }
    if (S.search === "searxng" && has("docker") && !S.searxUrl) a.push({ id: "searx", what: "Run SearXNG in Docker", detail: "Port 8888 on 127.0.0.1, JSON results enabled", gb: 0.2 });
    if (wantsApi) a.push({ id: "api", what: "Turn on the model API proxy", detail: "Port 8081, with per-account keys from Settings" });
    if (S.access === "cloudflare") a.push({ id: "cf", what: "Enable Cloudflare Access verification", detail: S.cfDomain });
    if (S.access === "tailscale") a.push({ id: "ts", what: "Turn on tailscale serve", detail: `HTTPS at https://${mc.tailscaleDns || mc.host + ".tailnet.ts.net"}` });
    a.push({ id: "save", what: "Save your Shiel configuration", detail: "~/.config/shiel/webui.json and stack.json" });
    if (S.autostart) a.push({ id: "svc", what: `Set up ${mc.svc}`, detail: `${mc.svcPath}, so Shiel starts with your computer` });
    else a.push({ id: "svc", what: "Start Shiel in the background", detail: "Run shiel start or shiel stop anytime" });
    a.push({ id: "start", what: "Start everything and verify it answers", detail: "Checks Shiel on http://127.0.0.1:8090" });
    return a;
  }
  const downloadGb = () => actions().reduce((s, x) => s + (x.gb || 0), 0);
  // Plain-language names for install steps. The technical wording stays as the step's detail.
  function plainLabel(x) {
    const id = String(x.id || ""), sz = x.gb ? ` (${fmtSize(x.gb)})` : "";
    if (id === "rocm-runtime") return "Set up graphics card support";
    if (id.startsWith("engine-") || id === "llama") return "Download the chat engine";
    if (id === "model") return /^Use /.test(x.what) ? "Use the AI model already on this computer" : `Download the AI model${sz}`;
    if (id.startsWith("model-")) return /^Convert/.test(x.what) ? "Prepare the AI model" : `Download the AI model${sz}`;
    if (id === "mmproj") return "Download picture reading";
    if (id === "lora") return "Download the extra add-on";
    if (id === "key") return "Set up a private key";
    if (id === "bench") return "Find the fastest setup";
    if (id === "ollama") return "Connect to Ollama";
    if (id === "server") return "Connect to your model server";
    if (id === "comfy" || id === "dt") return "Set up image tools";
    if (id === "native-code" || id === "claude" || id === "code" || id === "node") return "Set up Code mode";
    if (id === "api") return "Turn on the model API";
    if (id === "cf" || id === "ts") return "Set up remote access";
    if (id === "save") return "Save your settings";
    if (id === "svc") return /^Set up /.test(x.what) ? "Make Shiel start with your computer" : "Start Shiel in the background";
    if (id === "start") return "Start Shiel and check it works";
    if (/search|searx/i.test(id)) return "Set up web search";
    return x.what;
  }


  // Express summary helpers (match setup_plan.express_choices and the "expressTiers" list of the setup state)
  function mockExpress(modelId) {
    const mc = M(), d = mc.defaults;
    const m = CHAT_MODELS.find((x) => x.id === modelId) || CHAT_MODELS[0];
    const q = withState({ backend: "managed", model: m.id, ctx: d.ctx, parallel: d.parallel, vision: !!m.vision, lora: false, wantImages: false }, () => recommend());
    const gb = withState({ backend: "managed", model: m.id, quant: q, ctx: d.ctx, parallel: d.parallel, vision: !!m.vision, lora: false, wantImages: false, code: false, search: "builtin", access: "local", autostart: true }, () => downloadGb());
    return {
      gb, plan: { total_gb: gb, model_name: m.name },
      choices: { access: defaultAccess(), backend: "managed", model: m.id, quant: q, ctx: d.ctx, parallel: d.parallel,
        vision: !!m.vision, lora: false, wantImages: false, images: [], code: false, search: "builtin", api: false, autostart: true },
    };
  }
  const TIER_BLURB = {
    faster: "Answers quickly and uses less memory. Best for short questions.",
    balanced: "A good mix of speed and quality for everyday use.",
    smarter: "Writes better answers and handles harder questions, but replies more slowly.",
  };
  function mockTiers() {
    const d = M().defaults;
    // Neighbors of the recommended model by size, as setup_plan.express_tiers picks them.
    const sized = listedModels().slice().sort((a, b) => a.params - b.params), at = sized.findIndex((x) => x.id === d.model);
    const spec = [["faster", sized[at - 1]?.id], ["balanced", d.model], ["smarter", sized[at + 1]?.id]].filter(([, id]) => id);
    const seen = new Set(), out = [];
    for (const [tier, model] of spec) {
      if (seen.has(model)) continue;
      seen.add(model);
      const e = mockExpress(model);
      out.push({ tier, label: tier[0].toUpperCase() + tier.slice(1), blurb: TIER_BLURB[tier], recommended: tier === "balanced", choices: e.choices, plan: e.plan, gb: e.gb });
    }
    return out;
  }
  // Speed choices for Express: live from the server, mocked in the prototype, [] when the server doesn't send any.
  function expressTiers() {
    if (LIVE) return Array.isArray(LIVE_TIERS) ? LIVE_TIERS.filter((t) => t && t.choices && t.tier) : [];
    return mockTiers();
  }
  function expressSummary() {
    const list = expressTiers();
    const pick = list.length ? (list.find((t) => t.tier === S.tier) || list.find((t) => t.recommended) || list[0]) : null;
    let choices, plan, gb;
    if (pick) { choices = pick.choices; plan = pick.plan || {}; gb = pick.gb ?? plan.total_gb ?? 0; }
    else if (LIVE && LIVE_EXPRESS) { choices = LIVE_EXPRESS.choices; plan = LIVE_EXPRESS.plan || {}; gb = plan.total_gb || 0; }
    else { const e = mockExpress(M().defaults.model); choices = e.choices; plan = e.plan; gb = e.gb; }
    const m = CHAT_MODELS.find((x) => x.id === choices.model) || CHAT_MODELS[0];
    const oTags = ollamaTags();
    const ollama = LIVE ? LIVE_EXPRESS_OLLAMA : (oTags.length ? {
      choices: { access: defaultAccess(), backend: "ollama", ollamaTag: oTags[0].tag, wantImages: false, images: [], code: false, search: "builtin", api: false, autostart: true },
      plan: { total_gb: 0, model_name: oTags[0].tag },
    } : null);
    return { modelName: m.name, modelLabel: `${m.name} (${choices.quant})`, gb, choices, plan, ollama, tiers: list, tier: pick ? pick.tier : "" };
  }
  const tierTech = (t) => {
    const c = t.choices || {}, m = CHAT_MODELS.find((x) => x.id === c.model);
    return [m ? m.name : c.model, c.quant].filter(Boolean).join(" · ");
  };
  // Friendly download time at about 50 Mbit/s
  function dlTime(gb) {
    const min = gb / 0.375;
    if (min < 6) return "a few minutes";
    if (min < 20) return "about 15 minutes";
    if (min < 40) return "about 30 minutes";
    if (min < 90) return "about an hour";
    return `about ${Math.round(min / 60)} hours`;
  }
  // The address the desktop app should open once setup ends, when the plan says which port the web app uses.
  function webUrl() {
    const cands = [S.accessKnown ? S.accessUrl : "", S.express ? expressSummary().plan?.access_url : ""];
    for (const c of cands) {
      try { const u = new URL(c); if (u.port) return `http://127.0.0.1:${u.port}`; } catch (_) {}
    }
    // Setup may have moved the web app off 8090 (a busy port); the install snapshot says where it went.
    const web = Number(S.ports?.web);
    return web > 0 && web < 65536 ? `http://127.0.0.1:${web}` : "";
  }
  // The public address typed for Cloudflare, as https://host, or "" when it isn't one.
  const publicUrl = () => {
    const raw = (S.cfUrl || "").trim().replace(/^https:\/\//i, "").replace(/\/+$/, "");
    return /^[a-z0-9-]+(\.[a-z0-9-]+)+(:\d+)?$/i.test(raw) ? `https://${raw}` : "";
  };
  const setExpressFlag = (on) => { try { on ? localStorage.setItem("shielSetupExpress", "1") : localStorage.removeItem("shielSetupExpress"); } catch (_) {} };

  // ------------------------------------------------------------------ building blocks
  const choice = (name, value, title, desc, { checked, disabled, tag, tagCls, type = "radio", more = "", why = "" } = {}) => `
    <div class="choice${type === "checkbox" ? " multi" : ""}"><label class="choice-main">
      <input class="mk" type="${type}" name="${name}" value="${esc(value)}" ${checked ? "checked" : ""} ${disabled ? "disabled" : ""} data-k="${name}">
      <span class="choice-title">${title}</span>
      ${tag ? `<span class="choice-tag"><span class="tag ${tagCls || ""}">${tag}</span></span>` : ""}
      ${desc ? `<span class="choice-desc">${desc}</span>` : ""}
      </label>${why ? `<p class="why">${ico("alert")}<span>${why}</span></p>` : ""}
      ${more ? `<div class="choice-more">${more}</div>` : ""}
    </div>`;
  // `browse` ("folder" | "file") adds a Browse… button that opens the OS chooser, when this browser can use it
  const field = (k, label, { type = "text", hint = "", ph = "", value = "", browse = "" } = {}) => {
    const input = `<input type="${type}" id="f-${k}" data-text="${k}" placeholder="${esc(ph)}" value="${esc(value)}" autocomplete="off" spellcheck="false">`;
    return `
    <label class="field"><span class="field-label">${label}</span>
      ${browse && CAN_BROWSE ? `<span class="browse-row">${input}<button type="button" class="btn-quiet" data-act="browse" data-k="${k}" data-kind="${browse}" aria-label="Browse for ${esc(label.toLowerCase())}">Browse…</button></span>` : input}
      ${hint ? `<span class="field-hint">${hint}</span>` : ""}</label>`;
  };
  const sw = (k, title, desc, { disabled, why, more = "", checked = !!S[k] } = {}) => `
    <div class="switch-block"><label class="switch-row"><span class="switch-text"><span class="switch-title">${title}</span><span class="switch-desc">${desc}</span>${why ? `<span class="why">${ico("alert")}<span>${why}</span></span>` : ""}</span>
      <input type="checkbox" class="switch" data-k="${k}" ${checked ? "checked" : ""} ${disabled ? "disabled" : ""}></label>${more ? `<div class="switch-more">${more}</div>` : ""}</div>`;
  const head = (title, lead, dim = "") => `<header class="step-head"><h2 class="display">${title}${dim ? ` <span class="dim">${dim}</span>` : ""}</h2><p class="lead">${lead}</p></header>`;
  const recheck = (k, label = "Check again") => `<button type="button" class="btn small" data-act="recheck" data-what="${k}" ${S.checking === k ? 'aria-busy="true"' : ""}>${
    S.checking === k ? '<span class="door sm live" aria-hidden="true"></span><span class="live-text">Checking</span>' : ico("retry") + " " + label}</button>`;
  // Technical mode only: what the model is licensed under and whether work use is allowed
  const licenseLine = (m) => {
    if (!TECH || !m || !m.license) return "";
    const unknown = m.license === "unknown";
    return `<span class="meta">License: ${unknown ? "Unknown" : esc(m.license)} · Commercial use: ${unknown ? "Check the model page" : m.commercial_ok ? "Yes" : "No"}</span>`;
  };
  // Technical mode: the engines already on this computer, each with the choice to pin it, leave it out, or let the
  // benchmark decide (the default). The choice is S.engineUse[id], sent with the other choices.
  function foundEnginesSection() {
    const rows = foundEngines().map((f) => {
      const use = engineUseOf(f.id);
      const meta = [f.version && f.family === "llama" ? `build ${f.build ?? f.version}` : f.version, f.backend && f.family === "llama" ? ({ cuda: "CUDA", rocm: "ROCm", vulkan: "Vulkan", metal: "Metal", cpu: "CPU" }[f.backend] || f.backend) : ""].filter(Boolean).join(" · ");
      const radios = [["auto", "Let setup decide"], ["pin", "Use this one"], ["exclude", "Don't use"]].map(([v, lbl]) =>
        `<label><input type="radio" name="eu-${esc(f.id)}" id="eu-${esc(f.id)}-${v}" value="${v}" data-k="engineUse" data-eid="${esc(f.id)}" ${use === v ? "checked" : ""}><span>${lbl}</span></label>`).join("");
      const status = f.ok ? (use === "exclude" ? "Not used" : use === "pin" ? "Pinned" : "Usable") : "Not used";
      return `<li class="${f.ok ? "is-found" : "missing"}"><span class="found-ico">${ico(f.ok ? "found" : "missing")}</span>
        <span class="found-text"><span class="found-title">${esc(f.name || f.family)}</span>
          <small class="found-path">${esc(f.path)}</small>${meta ? `<small class="num">${esc(meta)}</small>` : ""}
          ${f.ok ? `<span class="segmented found-use" role="radiogroup" aria-label="Use ${esc(f.name || f.family)}">${radios}</span>`
            : `<small class="found-why">${esc(f.reason || "Shiel can't use it.")} Shiel installs its own copy instead.</small>`}</span>
        <span class="found-state">${status}</span></li>`;
    }).join("");
    return `<section class="group found-engines"><h3 class="group-title">Engines on this computer</h3>
      <p class="group-hint">Shiel starts these as they are and never changes them. When setup benchmarks, a usable one is tested with the downloads and kept if it is fastest; otherwise it is used in place of a download.</p>
      <ul class="found">${rows}</ul></section>`;
  }
  const ok = (text) => `<span class="inline-ok">${ico("check")} ${esc(text)}</span>`;
  const errMsg = (text) => `<span class="inline-err">${ico("fail")} ${esc(text)}</span>`;

  // What the GGUF header said about a custom model (exact numbers behind the fit bars).
  function ggufFacts(m) {
    if (m.localPath && !m.gguf) return `<p class="gguf-facts">Using ${esc(baseName(m.localPath))} from ${SRC_LABEL[m.localSource] || "this computer"}. Memory for context is estimated.</p>`;
    const g = m.gguf;
    if (!g) return `<p class="gguf-facts">Couldn't read the model's header, so context memory is estimated.</p>`;
    const kib = (b) => (b / 1024 >= 100 ? Math.round(b / 1024) : (b / 1024).toFixed(1)) + " KB";
    const bits = [`${esc(g.arch)}, ${g.layers} layers`];
    if (g.kvBytesPerToken) bits.push(`${kib(g.kvBytesPerToken)} of context memory per token`);
    if (g.swaLayers) bits.push(`${g.swaLayers} layers use a ${g.swaWindow}-token window (${kib(g.swaBytesPerToken)} per token, capped)`);
    if (!g.kvBytesPerToken && !g.swaBytesPerToken) bits.push("no growing context memory");
    if (g.moe) bits.push(`${g.moe.experts} experts, ${g.moe.used} active per token${g.moe.activeParams ? `, about ${Math.round(g.moe.activeParams * 10) / 10}B active of ${Math.round(g.params)}B` : ""}`);
    if (g.ctxTrain) bits.push(`trained for ${g.ctxTrain >= 1024 ? Math.round(g.ctxTrain / 1024) + "K" : g.ctxTrain} tokens`);
    const warn = g.ctxTrain && S.ctx * 1024 > g.ctxTrain ? ` <span class="why-inline">Context above ${Math.round(g.ctxTrain / 1024)}K may not work well.</span>` : "";
    return `<p class="gguf-facts">From the model file: ${bits.join(" · ")}.${warn}</p>`;
  }

  // GGUF files other apps already downloaded, offered as a starting point for a custom model.
  function localList() {
    const list = localGguf().filter((e) => !e.isMmproj);
    if (!list.length) return "";
    const cur = S.customModel?.localPath || "";
    return `<div class="local-gguf"><p class="field-label">Already on this computer</p><ul>${list.slice(0, 12).map((e) => {
      const q = entryQuant(e), on = cur === e.path || (S.customTested && S.customModel?.repo && e.repo && e.repo.toLowerCase() === S.customModel.repo.toLowerCase() && q === S.quant);
      return `<li${on ? ' class="on"' : ""}><span class="lg-name">${esc(e.name || baseName(e.path))}</span>
        <span class="lg-meta">${[q, e.sizeBytes ? fmt(e.sizeBytes / GiB) : "", SRC_LABEL[e.source] || e.source].filter(Boolean).map(esc).join(" · ")}</span>
        ${on ? `<span class="tag ok">In use</span>` : `<button type="button" class="btn small" data-act="uselocal" data-path="${esc(e.path)}">Use</button>`}</li>`;
    }).join("")}</ul>${list.length > 12 ? `<p class="group-hint after">${list.length - 12} more not shown.</p>` : ""}</div>`;
  }

  function howto(key, { open, after = "" } = {}) {
    const h = HOWTO[key], os = M().osKind;
    const steps = h.steps[os] || h.steps.any || h.steps.linux || [];
    const isOpen = open || S.openHowto.has(key);
    return `<details class="howto" data-howto="${key}" ${isOpen ? "open" : ""}><summary>${h.title}</summary><div class="howto-body">
      <ol>${steps.map(([text, cmd]) => `<li>${text}${cmd ? `<div class="cmd copy-row"><code class="copy-value">${esc(cmd)}</code><button type="button" class="btn small copy" data-copy="${esc(cmd)}">Copy</button></div>` : ""}</li>`).join("")}</ol>
      <p class="howto-links">${h.links.map(([href, label]) => ext(href, label)).join("")}</p>${after}</div></details>`;
  }

  // ------------------------------------------------------------------ step views
  const VIEWS = {
    machine() {
      const mc = M();
      const ex = expressSummary();
      const detailed = S.custom || TECH;
      const ollamaBtn = ex.ollama
        ? `<details class="howto more-ways"><summary>Other ways to set up</summary><div class="howto-body">
            <p class="muted">Already run models with Ollama? Shiel can use one of yours instead of downloading a model.</p>
            <p><button type="button" class="btn" data-act="express-ollama">Use Ollama (${esc(ex.ollama.choices.ollamaTag)}, 0 GB)</button></p></div></details>`
        : "";
      const tiers = ex.tiers.length > 1
        ? `<fieldset class="tiers"><legend class="sr-only">Pick a speed</legend>${ex.tiers.map((t) => `
          <label class="tier"><input class="mk" type="radio" name="tier" value="${esc(t.tier)}" data-k="tier" ${t.tier === ex.tier ? "checked" : ""}>
            <span class="tier-label">${esc(t.label)}${t.recommended ? ` <span class="tag accent">Recommended</span>` : ""}</span>
            <span class="tier-size num">About ${fmt(t.gb ?? t.plan?.total_gb ?? 0)}</span>
            <span class="tier-blurb">${esc(t.blurb || "")}</span>
            ${TECH ? `<span class="tier-tech">${esc(tierTech(t))}</span>` : ""}</label>`).join("")}</fieldset>`
        : "";
      const bits = [`It's about ${fmt(ex.gb)}`, `which takes ${dlTime(ex.gb)} on a typical home connection`];
      const eng = M().llama?.build ? "llama.cpp" : "";
      const techLine = TECH ? `<p class="express-tech num">${esc([ex.modelName, ex.choices.quant, eng].filter(Boolean).join(" · "))}</p>`
        : `<p class="express-quiet">Uses ${esc(ex.modelName)}</p>`;
      const expressCard = `<section class="express" aria-label="Set up Shiel for me">
        <h3 class="express-title">Set up Shiel for me</h3>
        ${ex.choices.tooSmall
          ? `<p class="express-desc">${esc(ex.choices.tooSmallMsg || "This computer doesn't have enough memory for a chat model.")}</p>`
          : `<p class="express-desc">Shiel will download a private AI model that runs only on this computer. ${bits.join(", ")}. You can add more later.${ex.gb > 10 ? " Keep this computer plugged in and on Wi-Fi." : ""}</p>
            ${ex.plan?.disk_ok === false ? `<p class="why">${ico("alert")}<span>Not enough free disk space: this needs about ${fmt(Math.ceil(ex.gb + 5))} and ${fmtDisk(mc.disk)} is free. Free some up, then press Check again.</span></p>
              <p><button type="button" class="btn" data-act="express-recheck" ${S.checkingAgain ? 'aria-busy="true" disabled' : ""}>${ico("retry")} ${S.checkingAgain ? "Checking" : "Check again"}</button></p>` : ""}
            ${tiers}${techLine}${ex.plan?.found_engine?.summary ? `<p class="express-quiet found-engine-line">${esc(ex.plan.found_engine.summary)}</p>` : ""}`}
        <div class="express-actions">
          ${ex.choices.tooSmall
            ? `<button type="button" class="btn" data-act="express-recheck" ${S.checkingAgain ? 'aria-busy="true" disabled' : ""}>${ico("retry")} ${S.checkingAgain ? "Checking" : "Check again"}</button>`
            : `<button type="button" class="btn-primary" data-act="express">Start setup</button>`}
          <button type="button" class="btn-quiet" data-goto="1">Choose options myself</button>
        </div>
      </section>${ollamaBtn}`;
      const grp = mc.accel === "rocm" ? (mc.found || []).find((f) => f.k === "amd-groups" && !f.ok) : null;
      const grpNote = grp ? `<div class="notice">${ico("alert")}<div><p><b>${esc(grp.t)}.</b> ${esc(grp.d)}</p></div></div>` : "";
      const warn = grpNote + (mc.accel === "rocm" && !hasRocm() && detailed
        ? `<div class="notice">${ico("alert")}<div><p><b>No system ROCm found — Shiel bundles ROCm libraries automatically.</b> Setup bundles user-space ROCm libraries via pip for ROCm inference and ComfyUI, and benchmarks ROCm vs Vulkan to keep whichever is faster.</p>
            <p class="muted">Make sure your user is in the <code>render</code> and <code>video</code> groups so the GPU device is accessible without sudo.</p>
            ${howto("rocm", { open: false, after: `<p>${recheck("rocm")}</p>` })}</div></div>`
        : mc.accel === "rocm" && detailed ? `<div class="notice ok">${ico("found")}<div><p><b>ROCm ready.</b> Setup can benchmark ROCm vs Vulkan engines (including Radiance) and run ComfyUI on the GPU.</p></div></div>`
          : mc.accel === "cpu" ? (detailed
            ? `<div class="notice">${ico("alert")}<div><p><b>No GPU found.</b> Small models still answer at a few words a second.
            Images are off by default here, because one picture would take many minutes.</p></div></div>`
            : `<p class="express-calm">This computer has no graphics card for AI, so setup picked a model that runs well without one. Replies appear a little more slowly, word by word.</p>`) : "");
      const NOT_NEEDED = /node|docker|tailscale|llama|draw things|rocm|comfy|searx|claude|gpu/i;
      const found = mc.found.filter((f) => {
        const isOk = f.ok || (f.k && has(f.k));
        return detailed || isOk || !(NOT_NEEDED.test(f.k || "") || NOT_NEEDED.test(f.t || ""));
      });
      const lead = detailed ? "Here's what setup found on this computer. Nothing has been installed or changed yet."
        : "Shiel is a private AI assistant that runs on this computer. Your chats stay here.";
      return head(detailed ? "Let's set up" : "Set up Shiel", lead, detailed ? "this computer" : "") + expressCard + warn + `
        <details class="howto found-details" ${detailed ? "open" : ""}><summary>What setup found on this computer</summary><div class="howto-body">
        <section class="group"><h3 class="group-title">Hardware</h3><dl class="facts">${mc.facts.map(([k, v]) => `<div class="kv"><dt>${esc(k)}</dt><dd>${esc(v)}</dd></div>`).join("")}</dl></section>
        <section class="group"><h3 class="group-title">Already here</h3><ul class="found">${found.map((f) => {
          const fixed = f.k && has(f.k), isOk = f.ok || fixed;
          const help = f.k && !fixed && f.k !== "rocm" && HOWTO[f.k] ? howto(f.k, { after: `<p>${recheck(f.k)}</p>` }) : "";
          return `<li class="${isOk ? "is-found" : "missing"}"><span class="found-ico">${ico(isOk ? "found" : "missing")}</span>
            <span class="found-text"><span class="found-title">${esc(fixed && f.fixT ? f.fixT : f.t)}</span><small>${esc(fixed && f.fixD ? f.fixD : f.d)}</small>${help}</span>
            <span class="found-state">${isOk ? "Found" : "Not found"}</span></li>`;
        }).join("")}</ul></section></div></details>`;
    },

    access() {
      const mc = M();
      const tsDns = mc.tailscaleDns || `${mc.host}.your-tailnet.ts.net`;
      const cfMore = `<div class="field-row">${field("cfUrl", "Public address", { value: S.cfUrl, ph: "https://chat.example.com" })}</div>
        <p class="field-hint">The address your Cloudflare Tunnel serves.</p>
        <div class="field-row">${field("cfDomain", "Team domain", { value: S.cfDomain, ph: "yourteam.cloudflareaccess.com" })}</div>
        <div class="field-row">${field("cfAud", "Application audience (AUD) tag", { value: S.cfAud, ph: "64 hex characters" })}
        <button type="button" class="btn-quiet" data-act="cftest">Test</button></div>
        <div class="field-row">${field("cfAdmin", "Admin email", { value: S.cfAdmin, ph: "you@example.com" })}</div>
        <p class="field-hint">Use the address Cloudflare Access signs you in with. It becomes the admin account. Test checks the team domain; the application tag is only checked at first sign-in.</p>
        ${S.cfTested ? ok(S.cfMsg || "Found your team domain") : S.cfErr ? errMsg(S.cfErr) : ""}${howto("cloudflare")}`;
      const tsMore = has("tailscale")
        ? `<p class="field-hint">Setup turns on <code>tailscale serve</code>, so your devices open <code>https://${esc(tsDns)}</code> with automatic HTTPS (supports mobile PWA &amp; push notifications).</p>`
        : `<p class="why">${ico("alert")}<span>Tailscale isn't signed in on this computer yet.</span></p>${howto("tailscale", { open: true, after: `<p>${recheck("tailscale")}</p>` })}`;
      return head("Who can use it", "Pick who can open Shiel. Everything stays private on your own hardware. You can change this later.") + `
        <fieldset class="group"><legend class="sr-only">Access</legend><div class="choices">
          ${currentAccess() ? choice("access", "keep", "Keep the current setting", `${esc(currentAccessText())}. Sign-in and the listen address stay as they are.`, { checked: S.access === "keep", tag: "Current", tagCls: "ok" }) : ""}
          ${choice("access", "local", "Only this computer", `Open it at <code>http://127.0.0.1:8090</code>. Nobody else can reach it, so there's no sign-in needed.${viewedRemotely() ? ` You are viewing this setup from another computer, so you'll reach it through an SSH tunnel after setup.` : ""}`, { checked: S.access === "local", tag: currentAccess() ? "" : "Simplest", tagCls: "accent" })}
          ${choice("access", "tailscale", "My Tailscale network (phones &amp; laptops)", "Private HTTPS across your devices, at home or away, with automatic app install and notifications.", { checked: S.access === "tailscale", tag: has("tailscale") ? "Found" : "", tagCls: "ok", more: S.access === "tailscale" ? tsMore : "" })}
          ${choice("access", "cloudflare", "Anywhere, through Cloudflare Access", "A Cloudflare Tunnel brings invited people in, and Access signs them in with their email.", { checked: S.access === "cloudflare", more: S.access === "cloudflare" ? cfMore : "" })}
        </div></fieldset>`;
    },

    chat() {
      const mc = M(), m = chatModel(), oTags = ollamaTags();
      const usedFound = S.backend === "managed" ? foundInUse() : null;
      const backends = `<fieldset class="group"><legend class="group-title">Where it runs</legend><div class="choices">
        ${usedFound
          ? choice("backend", "managed", "Use the llama.cpp already on this computer", `${esc(shortHome(usedFound.path))}${usedFound.build ? `, build ${esc(usedFound.build)}` : ""}. Nothing to download. Shiel starts and stops it automatically and never changes it.${TECH ? " To download Shiel's own copy instead, choose Don't use under Engines on this computer." : ""}`, { checked: S.backend === "managed", tag: "Recommended", tagCls: "accent" })
          : choice("backend", "managed", "Download llama.cpp for me", `The ${esc(mc.llama.build)} build, ${mc.llama.mb} MB. Shiel starts and stops it automatically.`, { checked: S.backend === "managed", tag: "Recommended", tagCls: "accent" })}
        ${mc.has.ollama && oTags.length ? choice("backend", "ollama", "Use Ollama", "Use a model Ollama already has pulled — instant setup, zero extra download.", { checked: S.backend === "ollama", tag: "Found", tagCls: "ok" }) : ""}
        ${choice("backend", "server", "Use a model server I already run", "llama-server, LM Studio, vLLM, or anything with an OpenAI-style API.", {
          checked: S.backend === "server",
          more: S.backend === "server" ? `<div class="field-row">${field("serverUrl", "Address", { value: S.serverUrl, ph: "http://127.0.0.1:8080" })}${field("serverKey", "API key, if it needs one", { type: "password", value: S.serverKey })}
            <button type="button" class="btn-quiet" data-act="servertest">Test</button></div>
            ${S.serverTested ? ok(S.serverMsg || "Connected") : S.serverErr ? errMsg(S.serverErr) : ""}` : "" })}
      </div></fieldset>`;
      const lead = "The model that answers in chats, writes image prompts and drives Code mode.";
      if (S.backend === "ollama") {
        return head("Chat model", lead) + backends + `
          <fieldset class="group"><legend class="group-title">Model</legend><div class="choices">${oTags.map((t) =>
            choice("ollamaTag", t.tag, esc(t.tag), `${fmt(t.gb || 8)} on disk. Ollama manages its own memory; the plan shows an estimate.`, { checked: S.ollamaTag === t.tag })).join("")}</div></fieldset>`;
      }
      if (S.backend === "server") return head("Chat model", lead) + backends + `<p class="group-hint">Your server's memory isn't counted in the plan, because setup can't see what it has loaded.</p>`;
      const rec = recommend();
      const qlist = m.localQuant ? [{ q: m.localQuant, qual: "The file you already have" }] : QUANTS;
      const rows = qlist.map((x) => {
        const f = fitOf(x.q), lp = llmParts(x.q), size = lp.file;
        const onDisk = lp.local && !m.localQuant ? ' <span class="tag ok">On disk</span>' : "";
        return `<label class="qrow fit-${f}" data-quant="${x.q}">
          <input class="mk" type="radio" name="quant" value="${x.q}" ${x.q === S.quant ? "checked" : ""} data-k="quant">
          <span class="q">${x.q}${x.q === rec ? ' <span class="tag accent">Recommended</span>' : ""}${onDisk}</span>
          <span class="qual">${esc(x.qual)}</span><span class="size num">${fmt(size)}</span>
          <span class="fit"><span class="tag ${FIT_TAG[f]}">${FIT_LABEL[f]}</span></span></label>`;
      }).join("");
      const ctxLabel = (k) => (k >= 1000 ? k / 1024 + "M" : k + "K");
      const kv = llmParts(S.quant).ctx;
      const customMore = S.model === "custom" ? `<div class="field-row">${field("customRepo", "Hugging Face GGUF repository", { value: S.customRepo, ph: "Qwen/Qwen3-14B-GGUF" })}
        <button type="button" class="btn-quiet" data-act="hftest">Check</button></div>
        ${S.customTested ? ok(S.customMsg) : S.customErr ? errMsg(S.customErr) : ""}
        ${S.customTested && S.customModel ? ggufFacts(S.customModel) : ""}
        ${localList()}` : "";
      const lpNow = S.backend === "managed" ? matchLocal(m, S.quant) : null;
      const reuse = lpNow && !m.localPath ? `<div class="panel reuse">${sw("useLocal", `Use the file you already have <span class="tag ok">0 GB download</span>`,
        `${esc(lpNow.name || baseName(lpNow.path))}, from ${SRC_LABEL[lpNow.source] || "this computer"}. <span class="path">${esc(lpNow.path)}</span>`)}</div>` : "";
      const engCands = eligibleEngines();
      const foundSection = TECH && foundEngines().length ? foundEnginesSection() : "";
      const engineSection = engCands.length >= 2 ? `<fieldset class="group"><legend class="group-title">Inference engine</legend>
        <p class="group-hint">Shiel can benchmark eligible engines on your exact model during setup, keep the fastest one, and delete the rest.</p>
        <div class="choices">
          ${choice("engine", "auto", "Auto-benchmark &amp; keep fastest",
            `Tests ${engCands.map((e) => esc(e.name)).join(", ")} and deletes the slower ones automatically.`,
            {
              checked: S.engine === "auto",
              tag: "Recommended",
              tagCls: "accent",
              more: S.engine === "auto" ? `<div class="segmented" role="radiogroup" aria-label="Benchmark use case">
                ${[["balanced", "Balanced"], ["chat", "Interactive chat"], ["code", "Coding / long context"]].map(([v, lbl]) =>
                  `<label><input type="radio" name="benchProfile" value="${v}" data-k="benchProfile" ${S.benchProfile === v ? "checked" : ""}><span>${lbl}</span></label>`).join("")}
                </div>
                ${mc.accel === "rocm" && has("docker") ? `<div class="panel" style="margin-top:8px">${sw("radianceVulkan", "Also benchmark Radiance Vulkan vs ROCm", "Includes Radiance's Vulkan backend alongside ROCm when supported by the build.")}</div>` : ""}` : "",
            })}
          ${engCands.map((e) => choice("engine", e.id, esc(e.name), `${esc(e.desc)} (${e.mb} MB)`, { checked: S.engine === e.id, tag: e.support === "experimental" ? "Experimental" : "", tagCls: "warn" })).join("")}
        </div></fieldset>` : "";
      const om = omlxState();
      const omlxSection = om.offer ? `<fieldset class="group"><legend class="group-title">Inference engine</legend>
        <p class="group-hint">${esc(m.name)} has an MLX build, the format Apple Silicon runs fastest.${om.use ? " The quantization below applies to llama.cpp; the MLX build is one fixed size." : ""}</p>
        <div class="choices">
          ${choice("engine", "auto", "oMLX", `Downloads the MLX build (${fmt(Number(om.mlx.gb))}). ${om.found ? "Uses the oMLX already on this computer." : "Setup installs oMLX for you."}`,
            { checked: !String(S.engine || "auto").toLowerCase().startsWith("llama"), tag: "Recommended", tagCls: "accent" })}
          ${choice("engine", "llama", "llama.cpp", "Runs the GGUF file chosen below.", { checked: String(S.engine || "").toLowerCase().startsWith("llama") })}
        </div></fieldset>` : "";
      return head("Chat model", lead + " The memory plan shows what fits.") + backends + `
        <fieldset class="group"><legend class="group-title">Model</legend><div class="choices">
          ${listedModels().map((x) => { const rec = x.id === recommendedModel(), alt = !rec && (x.alt_for || []).includes(recommendedModel()) ? x.alt_tag : "";
            return choice("model", x.id, esc(x.name), esc(x.desc) + licenseLine(x), { checked: S.model === x.id, tag: rec ? "Recommended" : esc(alt || ""), tagCls: rec ? "accent" : "" }); }).join("")}
          ${choice("model", "custom", "Another model from Hugging Face", "Paste any GGUF repository. Setup reads its files and sizes before anything downloads.", { checked: S.model === "custom", disabled: !LIVE, why: LIVE ? "" : "Available in live setup.", more: customMore })}
        </div></fieldset>
        ${foundSection}${engineSection}${omlxSection}
        <section class="group"><h3 class="group-title">Quantization</h3>
          <p class="group-hint">Smaller files fit in less memory and answer faster, and lose a little quality. Sizes are for ${esc(m.name)}.</p>
          <div class="quants" role="radiogroup" aria-label="Quantization">
            <div class="qhead" aria-hidden="true"><span></span><span>Quantization</span><span class="qual">Quality</span><span class="size">File</span><span>On this computer</span></div>
            ${rows}</div>
          ${reuse}
        </section>
        <section class="group"><h3 class="group-title">Context</h3>
          <p class="group-hint">How much text one chat can hold: messages, attachments and web pages it read. Each chat at once needs its own.</p>
          <div class="segmented" role="radiogroup" aria-label="Context per chat">${CTX.map((k) =>
            `<label><input type="radio" name="ctx" value="${k}" data-k="ctx" ${S.ctx === k ? "checked" : ""}><span>${ctxLabel(k)}</span></label>`).join("")}</div>
          <p class="seg-note">${ctxLabel(S.ctx)} tokens, about ${Math.round(S.ctx * 0.75)}K words per chat.</p>
          <div class="segmented seg-2" role="radiogroup" aria-label="Chats at once">${[1, 2, 4].map((n) =>
            `<label><input type="radio" name="parallel" value="${n}" data-k="parallel" ${S.parallel === n ? "checked" : ""}><span>${n} ${n === 1 ? "chat" : "chats"} at once</span></label>`).join("")}</div>
          <p class="seg-note">Context and working memory: ${fmt(kv)}. More chats wait their turn.</p>
        </section>
        <section class="group"><h3 class="group-title">Options</h3><div class="panel">
          ${sw("vision", "Read images and video", "Adds the image reader, ~0.9 GB.", { disabled: !m.vision, checked: !!(S.vision && m.vision), why: m.vision ? "" : `${esc(m.name)} reads text only.` })}
          ${sw("lora", "Unfiltered adapter", "Adds a switch to profiles that turns it on per chat.", { disabled: !m.lora, why: m.lora ? "" : `There's no built-in adapter for ${esc(m.name)}.` })}
        </div></section>`;
    },

    images() {
      const mc = M();
      const ask = `<fieldset class="group"><legend class="group-title">Set up image generation?</legend><div class="choices">
        ${choice("wantImages", "yes", "Yes, set it up", "Draw in the Image tab, and let the chat model make pictures when you ask.", {
          checked: S.wantImages, why: mc.accel === "cpu" ? "Without a GPU, one picture takes several minutes." : "" })}
        ${choice("wantImages", "no", "Not now", "Skip it for now. You can add images anytime later by running shiel setup.", { checked: !S.wantImages })}
      </div></fieldset>`;
      if (!S.wantImages) return head("Images", "Make pictures from a description, on this computer.") + ask;

      const models = IMAGE_MODELS.map((im) => {
        const v = variant(im), on = S.images.has(im.id) && !!v;
        const lic = v && im.terms && on
          ? `<label class="license${S.reveal === im.id ? " swing" : ""}"><input class="mk" type="checkbox" data-lic="${im.id}" ${S.licenses.has(im.id) ? "checked" : ""}>
             <span>I accept the ${ext(im.page, im.license)}. ${esc(im.terms)}</span></label>` : "";
        return choice("img", im.id, esc(im.name), `${esc(im.desc)}${licenseLine(im)}${v ? `<span class="meta num">${esc(v.label)} · ${fmt(v.dl)} download · up to ${fmt(v.peak)} while it draws</span>` : ""}`,
          { type: "checkbox", checked: on, disabled: !v, tag: im.base, why: !v ? im.none : v.slow ? "Takes several minutes per picture without a GPU." : "", more: lic });
      }).join("");
      const comfyModels = selectedImages().filter((im) => variant(im).engine === "comfy");
      const noRocm = mc.accel === "rocm" && !hasRocm();
      const comfyBlock = !comfyModels.length ? "" : `
        <fieldset class="group"><legend class="group-title">ComfyUI</legend>
          <p class="group-hint">${comfyModels.map((im) => esc(im.name)).join(" and ")} ${comfyModels.length > 1 ? "run" : "runs"} in ComfyUI. Use one you have, or let setup install it.</p>
          <div class="choices">
          ${mc.has.comfy ? choice("comfy", "existing", "Use the ComfyUI that's running", "Port 8188. Setup shares ~/ComfyUI-Shared/models so checkpoints and LoRAs show up in both.", { checked: S.comfy === "existing", tag: "Found", tagCls: "ok" }) : ""}
          ${choice("comfy", "folder", "Use my ComfyUI folder", "Point setup at the folder ComfyUI is installed in. Setup links its models folder.", {
            checked: S.comfy === "folder", more: S.comfy === "folder" ? `<div class="field-row">${field("comfyDir", "ComfyUI folder", { browse: "folder", value: S.comfyDir, ph: mc.osKind === "mac" ? "~/ComfyUI or /Applications/ComfyUI" : "~/ComfyUI" })}
              <button type="button" class="btn-quiet" data-act="comfydir">Check</button></div>
              ${S.comfyDirTested ? ok(S.comfyDirMsg || "ComfyUI folder verified") : S.comfyDirErr ? errMsg(S.comfyDirErr) : ""}${howto("comfy")}` : "" })}
          ${choice("comfy", "install", "Install ComfyUI for me", `Clones ComfyUI into ~/ComfyUI with its own Python environment and ${esc(mc.torch)}${noRocm ? " (bundles user-space ROCm libs, no /opt/rocm needed)" : ""}. About 4.6 GB.`, {
            checked: S.comfy === "install" })}
          ${choice("comfy", "url", "Use a ComfyUI on another computer", "Somewhere on your network, by its address.", {
            checked: S.comfy === "url", more: S.comfy === "url" ? `<div class="field-row">${field("comfyUrl", "Address", { value: S.comfyUrl, ph: "http://192.168.1.60:8188" })}<button type="button" class="btn-quiet" data-act="comfytest">Test</button></div>
              ${S.comfyTested ? ok(S.comfyMsg || "ComfyUI answered") : S.comfyErr ? errMsg(S.comfyErr) : ""}` : "" })}
          </div></fieldset>`;
      const dtModels = selectedImages().filter((im) => variant(im).engine === "drawthings");
      const dtBlock = !dtModels.length ? "" : `
        <fieldset class="group"><legend class="group-title">Draw Things</legend>
          <p class="group-hint">${dtModels.map((im) => esc(im.name)).join(" and ")} ${dtModels.length > 1 ? "render" : "renders"} with draw-things-cli, built for Apple Silicon: one process per picture, so nothing stays in memory between pictures.</p>
          <div class="choices">
          ${mc.has.drawthings ? choice("dt", "existing", "Use the draw-things-cli that's installed", `Found at ${esc(mc.details?.drawthings_bin || "~/.local/bin/draw-things-cli")}.`, { checked: S.dt === "existing", tag: "Found", tagCls: "ok" }) : ""}
          ${choice("dt", "install", "Install draw-things-cli for me", "The release build from Draw Things' GitHub into ~/.local/bin. About 280 MB. No sudo.", { checked: S.dt === "install", tag: mc.has.drawthings ? "" : "Recommended", tagCls: "accent" })}
          ${choice("dt", "path", "Use a copy I installed", "Homebrew's, or one you downloaded yourself.", {
            checked: S.dt === "path", more: S.dt === "path" ? `<div class="field-row">${field("dtPath", "Path to draw-things-cli", { browse: "file", value: S.dtPath, ph: "/opt/homebrew/bin/draw-things-cli" })}
              <button type="button" class="btn-quiet" data-act="dtpath">Check</button></div>
              ${S.dtPathTested ? ok(S.dtMsg || "draw-things-cli ready") : S.dtErr ? errMsg(S.dtErr) : ""}${howto("drawthings")}` : "" })}
          </div>
        </fieldset>`;
      const gated = selectedImages().filter(needsHf);
      const hf = gated.length ? `<section class="group"><h3 class="group-title">Hugging Face</h3>
        <p class="group-hint">${gated.map((im) => ext(variant(im).hf_repo ? "https://huggingface.co/" + variant(im).hf_repo : im.page, esc(im.name))).join(" and ")} ${gated.length > 1 ? "are" : "is"} gated: Hugging Face only lets you download ${gated.length > 1 ? "them" : "it"} after you accept the license on ${gated.length > 1 ? "their pages" : "its page"}, signed in.</p>
        ${field("hfToken", "Hugging Face token", { type: "password", value: S.hfToken, ph: "hf_…", hint: "Used only for these downloads. Stored on this computer." })}
        ${howto("hf")}</section>` : "";
      return head("Images", "Make pictures from a description, on this computer.") + ask + `
        <fieldset class="group"><legend class="group-title">Models</legend>
        <p class="group-hint">Only one loads at a time, and it unloads after 15 quiet minutes so the chat model gets the memory back.</p>
        <div class="choices">${models}</div>
        <p class="group-hint after">More checkpoints and LoRAs from Civitai can be added later, from the Image tab.</p></fieldset>
        ${dtBlock}${comfyBlock}${hf}`;
    },

    extras() {
      const mc = M();
      const claudeFound = has("claude");
      const claudeMore = (S.codeHarness !== "claude" && S.codeHarness !== "both") ? "" : `
        <p class="field-hint">${claudeFound
          ? `Found Claude Code${mc.details?.claude_version ? ` (${esc(mc.details.claude_version)})` : ""} at <code>${esc(mc.details?.claude_bin || "~/.local/bin/claude")}</code>.`
          : "Setup installs the native Claude Code CLI into <code>~/.local/bin</code> (no Node.js required)."}</p>
        <p class="field-hint">Claude Code runs against your local model through Shiel's API proxy (port 8081).</p>`;
      const qwenMore = has("node") || mc.osKind === "windows" ? "" : `<p class="field-hint">Setup bundles standalone Node.js 22 automatically into <code>~/.local/share/shiel-app/node</code> (no sudo).</p>`;
      const customMore = S.codeHarness !== "custom" ? "" : `
        ${field("customAgentId", "Harness ID", { value: S.customAgentId, ph: "opencode", hint: "Lowercase letters, numbers, or hyphens." })}
        ${field("customAgentLabel", "Display name", { value: S.customAgentLabel, ph: "OpenCode" })}
        ${field("customAgentCmd", "Command", { browse: "file", value: S.customAgentCmd, ph: "opencode", hint: "Binary name on PATH or full executable path." })}
        ${field("customAgentArgs", "Arguments", { value: S.customAgentArgs, ph: "--acp", hint: "Space-separated flags to launch the agent in ACP mode." })}`;
      const harnessGroup = !S.code ? "" : `
        <fieldset class="group"><legend class="group-title">Coding harness</legend>
          <p class="group-hint">Shiel Code is Shiel's built-in coding harness. You can also use Claude Code, Qwen Code, or bring any Agent Client Protocol (ACP) harness.</p>
          <div class="choices">
            ${choice("codeHarness", "native", "Shiel Code", `Built-in local coding harness tuned for local models with Context Guard. Zero external downloads. ${sandboxNote()}`, { checked: S.codeHarness === "native", tag: "Recommended", tagCls: "accent" })}
            ${choice("codeHarness", "claude", "Claude Code", "Dedicated per-session agent with Plan mode, subagents, rewind, fork, and Connectors.", { checked: S.codeHarness === "claude", more: claudeMore })}
            ${choice("codeHarness", "both", "Claude Code + Qwen Code", "Claude Code as the default, with Qwen Code available in the session agent picker.", { checked: S.codeHarness === "both", more: S.codeHarness === "both" ? claudeMore + qwenMore : "" })}
            ${choice("codeHarness", "qwen", "Qwen Code", "Shared Qwen Code daemon (port 4170) pointed at your local model.", { checked: S.codeHarness === "qwen", more: S.codeHarness === "qwen" ? qwenMore : "" })}
            ${choice("codeHarness", "custom", "Bring your own harness (ACP)", "Connect any coding agent that speaks the Agent Client Protocol.", { checked: S.codeHarness === "custom", more: customMore })}
          </div>
        </fieldset>`;
      const searxRec = loraOn();
      const searxMore = S.search !== "searxng" ? "" : has("docker")
        ? `<p class="field-hint">Docker is here, so setup runs SearXNG for you on port 8888. Already run one? Enter its address instead.</p>
           ${field("searxUrl", "Address of your SearXNG (optional)", { value: S.searxUrl, ph: "http://127.0.0.1:8888" })}`
        : `<p class="why">${ico("alert")}<span>Setup can run SearXNG for you once Docker is installed. Or enter the address of one you run.</span></p>
           ${field("searxUrl", "Address of your SearXNG", { value: S.searxUrl, ph: "http://127.0.0.1:8888" })}
           ${howto("docker", { after: `<p>${recheck("docker")}</p>` })}${howto("searxng")}`;
      return head("Extras", "Optional parts. Each one can be turned on later.") + `
        <section class="group"><div class="panel">
          ${sw("code", "Code mode", "Lets a coding harness work in folders you pick: edits inside the project proceed while commands ask for approval.", { disabled: mc.osKind === "windows", why: mc.osKind === "windows" ? "Code mode currently supports macOS and Linux." : "" })}
          ${sw("api", "Model API", "Gives each account a key for coding agents and other apps that speak the OpenAI or Anthropic API.")}
          ${sw("autostart", "Start with the computer", `Adds a ${esc(mc.svc)} so Shiel starts automatically. Without it, run <code>shiel start</code> whenever you want.`)}
        </div></section>
        ${harnessGroup}
        <fieldset class="group"><legend class="group-title">Web search</legend>
          ${searxRec ? `<p class="group-hint">You turned on the Unfiltered adapter, so SearXNG is recommended: it asks many engines at once and filters nothing itself.</p>` : ""}
          <div class="choices">
          ${choice("search", "builtin", "Built in", "Works with no setup. Results come from public search engines.", { checked: S.search === "builtin" })}
          ${choice("search", "brave", "Brave Search API", "Steadier results. The free plan covers a few thousand searches a month.", {
            checked: S.search === "brave", more: S.search === "brave" ? field("braveKey", "Brave Search API key", { type: "password", value: S.braveKey }) + howto("brave") : "" })}
          ${choice("search", "searxng", "SearXNG", "Your own search engine. It asks many engines at once and adds no filtering of its own.", {
            checked: S.search === "searxng", tag: searxRec ? "Recommended" : "", tagCls: "accent", more: searxMore })}
          </div>
        </fieldset>`;
    },

    review() {
      if (S.install) return installView();
      if (S.express) {
        const dErr = S.diskErr
          ? `<div class="notice bad">${ico("fail")}<div><p><b>Not enough free disk space.</b> ${esc(S.installErr)}</p>
              <p><button type="button" class="btn" data-act="express-again">${ico("retry")} Try again</button> <button type="button" class="btn-quiet" data-act="leave-express">Choose options myself</button></p></div></div>`
          : S.installErr
            ? `<div class="notice bad">${ico("fail")}<div><p><b>Setup couldn't start.</b> ${esc(S.installErr)}</p>
              <p><button type="button" class="btn" data-act="express-again">${ico("retry")} Try again</button> <button type="button" class="btn-quiet" data-act="leave-express">Choose options myself</button></p></div></div>`
            : "";
        return (S.diskErr ? head("Free up some space", "Setup needs more free disk space than this computer has now.")
          : head("Setting up Shiel", "Getting ready. This takes a moment.")) + dErr;
      }
      const acts = actions(), dl = downloadGb(), m = chatModel();
      const accessText = S.access === "keep" ? esc(currentAccessText()) : { local: "Only this computer", cloudflare: `Cloudflare Access, ${esc(S.cfDomain)}`, tailscale: "My Tailscale network" }[S.access] || "Only this computer";
      const engPlan = selectedEngines();
      const om = omlxState();
      const engLabel = om.use ? "oMLX" : engPlan.autoBench ? `auto-benchmark (${engPlan.list.map((e) => e.name).join(" vs ")})`
        : engPlan.list[0] ? engPlan.list[0].name : "llama.cpp";
      const foundUsed = S.backend === "managed" ? (engPlan.list.find((e) => e.source === "found") || (engPlan.list.length ? null : foundLlamaPick())) : null;
      const foundSmall = foundUsed ? `<small class="found-engine-line">${esc(foundLine(foundUsed, engPlan.autoBench))}</small>` : "";
      const chatText = S.backend === "managed" ? `${esc(m.name)}, ${esc(om.use ? (om.mlx.quant || "MLX") : S.quant)}<small>${esc(engLabel)}, ${S.ctx}K context, ${S.parallel} at once${S.vision && m.vision ? ", reads images" : ""}${S.lora && m.lora ? ", Unfiltered adapter" : ""}</small>${foundSmall}`
        : S.backend === "ollama" ? `${esc(S.ollamaTag)}<small>Ollama</small>` : `Your server<small>${esc(S.serverUrl)}</small>`;
      const comfyText = { existing: "your ComfyUI", folder: "your ComfyUI folder", install: "a new ComfyUI", url: "ComfyUI at " + esc(S.comfyUrl) }[S.comfy];
      const imgText = selectedImages().length ? selectedImages().map((im) => esc(im.name)).join(", ") + `<small>${[usesDt() && "Draw Things", usesComfy() && comfyText].filter(Boolean).join(" and ")}</small>` : "None";
      const hLabel = S.code && ({ native: "Shiel Code", claude: "Claude Code", qwen: "Qwen Code", both: "Claude Code + Qwen Code", custom: S.customAgentLabel || S.customAgentId || "Custom ACP" }[S.codeHarness] || "Code mode");
      const wantsApi = S.api || (S.code && ["native", "claude", "both"].includes(S.codeHarness));
      let extras = [hLabel, wantsApi && "Model API", { builtin: "built-in search", brave: "Brave Search", searxng: "SearXNG search" }[S.search], S.autostart && "starts with the computer"].filter(Boolean).join(", ");
      extras = extras.charAt(0).toUpperCase() + extras.slice(1);
      const row = (k, v, step) => `<div class="kv"><dt>${k}</dt><dd>${v}</dd><dd class="kv-act"><button type="button" class="link" data-goto="${step}">Change</button></dd></div>`;
      const lowDisk = S.diskErr || (M().disk > 0 && dl > M().disk - 5);
      const againBtn = lowDisk ? `<p><button type="button" class="btn" data-act="express-recheck" ${S.checkingAgain ? 'aria-busy="true" disabled' : ""}>${ico("retry")} ${S.checkingAgain ? "Checking" : "Check again"}</button></p>` : "";
      const errBanner = S.installErr || lowDisk ? `<div class="notice bad">${ico("fail")}<div><p><b>${lowDisk ? "Not enough free disk space." : "Could not start install."}</b> ${esc(S.installErr || `This needs ${fmt(dl)} and ${fmtDisk(M().disk)} is free.`)}</p>${againBtn}</div></div>` : "";
      return head("Review", "Check the plan. Nothing changes on this computer until you press Install.", "and install") + errBanner + `
        <section class="group"><dl class="summary">
          ${row("Who can use it", accessText, 1)}${row("Chat model", chatText, 2)}${row("Images", imgText, 3)}${row("Extras", extras || "None", 4)}
        </dl></section>
        <section class="group"><h3 class="group-title">What Install will do</h3>
          <ol class="actions">${acts.map((x) => `<li class="wait"><span class="st"><span class="pending-dot"></span></span><span class="what">${esc(x.what)}</span>
            <span class="amt num">${x.gb ? fmtSize(x.gb) : ""}</span><span class="detail">${esc(x.detail)}</span></li>`).join("")}</ol>
          <p class="actions-total"><span>Downloads resume if the connection drops, and files are verified before use. If a step fails, you can retry just that step.</span>
            <span class="total">Total <b class="num">${fmt(dl)}</b></span></p>
        </section>`;
    },

    done() {
      const mc = M();
      const host = S.accessUrl || ({ tailscale: `https://${mc.tailscaleDns || mc.host + ".your-tailnet.ts.net"}` }[effectiveAccess()]) || "http://127.0.0.1:8090";
      const webPort = S.ports?.web || 8090;
      // Shiel binds to the server's own loopback unless Tailscale is on, so a loopback link is dead when this page was opened from another machine.
      const loopbackHost = /^https?:\/\/(127\.0\.0\.1|localhost|\[::1\])(:|\/|$)/.test(host);
      const remoteLoopback = !EMBEDDED && viewedRemotely() && loopbackHost && effectiveAccess() !== "tailscale";
      const tsAdmin = !EMBEDDED && S.access === "tailscale";
      const phones = ["tailscale", "cloudflare"].includes(effectiveAccess());
      const invite = "Create your account, then invite each person from Admin &gt; Users.";
      const localSetupUrl = `http://127.0.0.1:${webPort}/auth/setup`;
      const sshCmd = `ssh -L ${webPort}:127.0.0.1:${webPort} <user>@${location.hostname}`;
      // live setup says whether ComfyUI answered; the static preview has nothing to ask
      const comfyDown = LIVE && usesComfy() && S.comfyStatus !== "running";
      const todo = [
        comfyDown && "ComfyUI isn't running, so images won't work yet. Start it, then open the Image tab.",
        usesComfy() && S.comfy === "url" && `Put these image models on your ComfyUI computer: ${selectedImages().filter((im) => variant(im).engine === "comfy").map((im) => im.name).join(", ")}.`,
      ].filter(Boolean);
      const sandboxFix = S.code && (S.sandbox === "missing" || S.sandbox === "blocked") ? sandboxHelp(S.sandbox) : "";
      const svcs = [
        S.backend === "managed" && ["Model server", `llama.cpp, port ${S.ports?.model || 8080}`],
        S.backend === "ollama" && ["Model server", `Ollama (${S.ollamaTag})`],
        S.backend === "server" && ["Model server", S.serverUrl],
        ["Web app", `port ${S.ports?.web || 8090}`],
        usesComfy() && !comfyDown && ["ComfyUI", S.comfy === "url" ? S.comfyUrl : "port 8188"],
        usesDt() && ["Draw Things", "draw-things-cli, started per picture"],
        S.code && S.codeHarness === "native" && ["Shiel Code", "built-in" + sandboxWord()],
        S.code && (S.codeHarness === "claude" || S.codeHarness === "both") && ["Claude Code", "per session" + sandboxWord()],
        S.code && (S.codeHarness === "qwen" || S.codeHarness === "both") && ["Qwen Code", "port 4170"],
        S.code && S.codeHarness === "custom" && [S.customAgentLabel || S.customAgentId || "Custom agent", "ACP"],
        (S.api || (S.code && ["native", "claude", "both"].includes(S.codeHarness))) && ["Model API", "port 8081"],
        S.search === "searxng" && ["SearXNG", S.searxUrl || "Docker, port 8888"],
      ].filter(Boolean);
      const technical = `<div class="done-facts">
          <section class="group"><h3 class="group-title">Running now</h3><dl class="services">${svcs.map(([n, w]) => `<div class="kv"><dt><span class="on" aria-hidden="true"></span>${esc(n)}</dt><dd class="num">${esc(w)}</dd></div>`).join("")}</dl></section>
          <section class="group"><h3 class="group-title">Where things live</h3><dl class="paths">${mc.paths.map(([k, v]) => `<div class="kv"><dt>${esc(k)}</dt><dd><code>${esc(v)}</code></dd></div>`).join("")}</dl></section>
        </div>${EMBEDDED ? "" : `<p class="group-hint">Anytime you want to open Shiel again, change models, or add features, run <code>shiel</code> or <code>shiel setup</code>.</p>`}`;
      return `<div class="done-hero">
          <span class="done-door" aria-hidden="true"><img src="shiel-glyph-light.svg" alt="" width="132" height="162"><span class="done-check">${ico("check")}</span></span>
          <h2 class="display hero">Shiel is ready</h2>
          <p class="lead">${EMBEDDED
            ? `Your private assistant is set up and runs on this computer.${phones ? ` ${invite}${loopbackHost ? "" : ` Your address is <code>${esc(host)}</code>.`}` : ""}`
            : remoteLoopback
              ? `Shiel listens only on the server's own address, <code>127.0.0.1</code>, so a link from this computer would open nothing. Run this on the computer you are using now, then open <code>http://127.0.0.1:${esc(webPort)}</code>.`
            : tsAdmin
              ? `Create your account first, on the computer that runs Shiel, at <code>${esc(localSetupUrl)}</code>. No setup token is needed there. Then invite each person from Admin &gt; Users. Your address is <code>${esc(host)}</code>.`
            : TECH || effectiveAccess() !== "local"
              ? `Open it at <code>${esc(host)}</code>. ${effectiveAccess() === "local" ? "Bookmark it, or add it to your Dock or Home Screen from the browser's menu." : phones ? invite : ""}`
              : "Your private assistant runs on this computer. Press Open Shiel, then bookmark the page so it's easy to find next time."}</p>
          ${S.portNotice ? `<p class="group-hint">${esc(S.portNotice)}</p>` : ""}
          ${todo.map((t) => `<p class="group-hint">${esc(t)}</p>`).join("")}
          ${sandboxFix}
          ${remoteLoopback ? `<p class="done-go"><code>${esc(sshCmd)}</code></p>` : ""}
          <p class="done-go">${EMBEDDED
            ? `<button type="button" class="btn-ground btn-lg" data-act="open-embedded">Open Shiel ${ico("arrow")}</button>`
            : remoteLoopback ? ""
            : tsAdmin ? `${viewedRemotely() ? "" : `<a class="btn-ground btn-lg" href="${esc(localSetupUrl)}" target="_blank" rel="noopener">Create admin account ${ico("ext")}</a> `}<a class="${viewedRemotely() ? "btn-ground" : "btn-quiet"} btn-lg" href="${esc(host)}" target="_blank" rel="noopener">Open on Tailscale</a>`
            : `<a class="btn-ground btn-lg" href="${esc(host)}" target="_blank" rel="noopener">Open Shiel ${ico("ext")}</a>`}</p>
          ${phones ? `<p class="done-share"><a class="btn-quiet" href="https://docs.shiel.app/sharing/" target="_blank" rel="noopener">Phones and sharing ${ico("ext")}</a></p>` : ""}
        </div>
        <details class="logbox done-tech" ${TECH ? "open" : ""}><summary>Technical details</summary>${technical}</details>`;
    },
  };

  // ------------------------------------------------------------------ install view + live SSE / mock runner
  const showDet = () => (S.showDetails === null ? (S.custom || TECH) : S.showDetails);
  function installView() {
    const I = S.install;
    const all = I.items.length > 0 && I.items.every((x) => x.state === "done");
    const fi = I.items.findIndex((x) => x.state === "fail"), failed = fi >= 0;
    const P = installProgress(), det = showDet();
    const downloading = !failed && !all && I.items.some((x) => x.gb && x.state === "run");
    const tries = (i) => Math.max(I.items[i]?.tries || 0, (S.fails[i] || 0) + 1);
    const failBox = failed ? `<div class="notice bad fail-box">${ico("fail")}<div>
        <p><b>${esc(plainLabel(I.items[fi]))} didn't finish.</b> ${esc(I.items[fi].err || "Something went wrong.")}</p>
        <p class="fail-acts"><button type="button" class="btn-primary" data-act="retry" data-i="${fi}">${ico("retry")} Try again</button>
          ${tries(fi) >= 2 ? `<button type="button" class="btn-quiet" data-act="copy-log">${S.copied ? "Copied" : "Still stuck? Copy details"}</button>` : ""}</p></div></div>` : "";
    const stoppedBox = S.stopped ? `<div class="notice bad fail-box" role="alert">${ico("fail")}<div><p><b>Setup stopped.</b> ${EMBEDDED
        ? `Press Try again; the download resumes.</p><p class="fail-acts"><button type="button" class="btn-primary" data-act="relaunch">${ico("retry")} Try again</button></p>`
        : `Run <code>shiel setup</code>; the download resumes.</p>`}</div></div>` : "";
    return head(all ? (S.express ? "Shiel is installed" : "Installed") : failed ? "Setup paused" : S.express ? "Setting up Shiel" : "Installing",
      all ? "Everything is in place and answering."
        : failed ? "One step didn't finish. What's done stays done, and trying again carries on from there."
          : "Keep this window open until it says Shiel is ready. If you close it by accident, open Shiel again and setup picks up where it left off.") + stoppedBox + failBox + `
      <div class="progress${failed ? " failed" : all ? " complete" : ""}">
        <div class="progress-big"><span class="num" id="progPct">${Math.round(P.frac * 100)}%</span><span class="progress-eta" id="progEta" aria-live="off">${esc(P.eta)}</span></div>
        <div class="pbar" role="progressbar" aria-label="Install progress" aria-valuemin="0" aria-valuemax="100" aria-valuenow="${Math.round(P.frac * 100)}"><i id="progBar" style="width:${(P.frac * 100).toFixed(1)}%"></i></div>
        <div class="progress-head"><span class="num" id="progSteps">${P.steps}</span><span class="num" id="progGb">${P.gb}</span></div>
        ${downloading ? `<p class="tip" id="waitTip"><b>While you wait</b> ${esc(WAIT_TIPS[S.tipI % WAIT_TIPS.length])}</p>` : ""}
      </div>
      <p class="det-row"><button type="button" class="btn-quiet small" data-act="toggle-details" aria-expanded="${det}">${det ? "Hide details" : "Show details"}</button></p>
      <ol class="actions${det ? "" : " det-off"}" id="actionList">${I.items.map((x, i) => `<li class="${x.state}" data-i="${i}">
        <span class="st">${x.state === "done" ? ico("check") : x.state === "run" ? '<span class="door live" aria-hidden="true"></span>' : x.state === "fail" ? ico("fail") : '<span class="pending-dot"></span>'}</span>
        <span class="what${x.state === "run" ? " live-text" : ""}">${esc(plainLabel(x))}</span>
        <span class="amt num">${itemAmount(x)}</span>
        ${x.state === "run" ? `<span class="note">${esc(x.note || "")}</span>` : ""}
        ${x.state === "fail" ? `<span class="err-line">${esc(x.err || "")}</span>${TECH && x.errDetail ? `<span class="err-detail">${esc(x.errDetail)}</span>` : ""}` : ""}
        <span class="detail tech">${esc([x.what, x.detail].filter(Boolean).join(": "))}${x.state === "fail" && !TECH && x.errDetail ? `<br>${esc(x.errDetail)}` : ""}</span>
        ${x.gb && (x.state === "run" || x.state === "fail") ? `<span class="bar"><i style="width:${((x.p || 0) * 100).toFixed(1)}%"></i></span>` : ""}
      </li>`).join("")}</ol>
      ${det ? `<details class="logbox"><summary>Show the log</summary><pre class="log" id="log">${logHtml(I.log)}</pre></details>` : ""}`;
  }

  const logHtml = (lines) => lines.map((ln) => {
    const m = /^(\[[\d:]+\])(.*)$/.exec(ln) || [null, "", ln];
    const cls = /^\s*error:/.test(m[2]) ? "err" : /^\s{2,}/.test(m[2]) ? "ok" : "";
    return `<span class="t">${esc(m[1])}</span><span${cls ? ` class="${cls}"` : ""}>${esc(m[2])}</span>`;
  }).join("\n");
  const itemAmount = (x) => (x.gb ? (x.state === "run" ? `${fmtSize(x.gb * (x.p || 0))} of ` : "") + fmtSize(x.gb) : "");

  function installProgress() {
    const its = S.install.items;
    const done = its.filter((x) => x.state === "done").length;
    const w = (x) => Math.max(x.gb || 0, 0.1);
    const W = its.reduce((s, x) => s + w(x), 0) || 1;
    const frac = its.reduce((s, x) => s + w(x) * (x.state === "done" ? 1 : x.p || 0), 0) / W;
    const total = its.reduce((s, x) => s + (x.gb || 0), 0), got = its.reduce((s, x) => s + (x.gb || 0) * (x.state === "done" ? 1 : x.p || 0), 0);
    return { frac, steps: `${done} of ${its.length} steps done`, gb: total ? `${fmt(got)} of ${fmt(total)} downloaded` : "", eta: etaText(total, got, its) };
  }
  // Time left from the live download rate (downloaded GB over elapsed time, smoothed); hidden for the first ~10 s.
  function etaText(total, got, its) {
    if (its.some((x) => x.state === "fail") || its.every((x) => x.state === "done") || !total) return "";
    const now = Date.now(), R = S.rate || (S.rate = { t0: now, last: { t: now, g: got }, ema: 0 });
    const dt = (now - R.last.t) / 1000;
    if (dt >= 1) {
      const inst = Math.max(0, got - R.last.g) / dt;
      R.ema = R.ema ? R.ema * 0.8 + inst * 0.2 : inst;
      R.last = { t: now, g: got };
    }
    if (now - R.t0 < 10000 || !(R.ema > 0)) return "";
    const rem = total - got;
    if (rem <= 0.02) return "Finishing up";
    const secs = rem / R.ema, mins = secs / 60;
    if (secs < 60) return "Less than a minute left";
    if (mins <= 3) return "A few minutes left";
    if (mins < 90) return `About ${mins > 20 ? Math.round(mins / 5) * 5 : Math.round(mins)} minutes left`;
    return `About ${Math.round(mins / 60)} hours left`;
  }

  function applySnapshot(snap) {
    if (!snap) return;
    S.install = { items: snap.items || [], log: snap.log || [] };
    if (snap.access_url) { S.accessUrl = snap.access_url; S.accessKnown = true; }
    S.ports = snap.ports || null; S.portNotice = snap.port_notice || "";
    S.comfyStatus = snap.comfy || "";
    S.sandbox = snap.sandbox || "";
    paintInstall();
  }

  // The install runs in the setup server. If it stops answering for a few seconds, say how to carry on, and
  // recover once a server answers again (a new `shiel setup`, or the same one).
  let WATCH = 0;
  const installUnfinished = () => !!S?.install && !S.install.items.every((x) => x.state === "done");
  function watchServer() {
    if (WATCH || !LIVE) return;
    let silentSince = Date.now();
    const tick = async () => {
      let data = null;
      try {
        const r = await fetch("/api/setup/state", { cache: "no-store", signal: AbortSignal.timeout(10000) });
        if (r.ok) data = await r.json();
      } catch (_) {}
      if (!data) {
        silentSince = silentSince || Date.now();
        if (!S.stopped && Date.now() - silentSince >= 5000 && installUnfinished()) { S.stopped = true; render(); }
        WATCH = setTimeout(tick, 2000);
        return;
      }
      // a restarted server has no install: reload, and the saved answers lead back to Install
      if (S.stopped && !data.install) { location.reload(); return; }
      WATCH = 0; S.stopped = false;
      if (data.install) {
        applySnapshot(data.install);
        if (data.install.running && !SSE) connectSSE();
      }
      render();
    };
    WATCH = setTimeout(tick, 2000);
  }

  function connectSSE() {
    if (SSE) { try { SSE.close(); } catch (_) {} }
    SSE = new EventSource("/api/setup/events");
    SSE.onmessage = (e) => {
      let ev;
      try { ev = JSON.parse(e.data); } catch (_) { return; }
      if (ev.type === "snapshot" && ev.snapshot) {
        applySnapshot(ev.snapshot);
        if (!ev.snapshot.running) { try { SSE.close(); } catch (_) {} SSE = null; }
      } else if (ev.type === "item" && S.install && S.install.items[ev.index]) {
        S.install.items[ev.index] = ev.item;
        paintInstall();
      } else if (ev.type === "log" && S.install) {
        S.install.log.push(ev.line);
        paintInstall();
      }
    };
    SSE.onerror = () => {
      if (SSE && SSE.readyState === EventSource.CLOSED) SSE = null;
      watchServer();
    };
  }

  async function startInstall() {
    S.installErr = ""; S.diskErr = false;
    if (!LIVE) {
      S.install = { items: actions().map((x) => ({ ...x, state: "wait", p: 0, tries: 0 })), log: [] };
      render(); tickMock();
      return;
    }
    try {
      const r = await fetch("/api/setup/install", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ choices: exportChoices() }),
      });
      const data = await r.json();
      if (!r.ok) {
        S.installErr = data.error || "Could not start installation.";
        S.diskErr = data.code === "disk";
        render();
        return;
      }
      applySnapshot(data.snapshot);
      render();
      connectSSE();
    } catch (e) {
      S.installErr = "Lost connection to setup server: " + e.message;
      render();
    }
  }

  const stamp = () => new Date().toTimeString().slice(0, 8);
  function tickMock() {
    const I = S.install;
    if (!I) return;
    const x = I.items.find((y) => y.state === "run") || I.items.find((y) => y.state === "wait");
    if (!x) { render(); return; }
    if (I.items.some((y) => y.state === "fail")) return;
    if (x.state === "wait") { x.state = "run"; x.tries++; x.note = ""; I.log.push(`[${stamp()}] ${x.what}: ${x.detail}`); }
    const total = x.gb ? Math.min(4.5, 0.8 + x.gb * 0.12) : 0.5 + Math.random() * 0.6;
    x.p = Math.min(1, x.p + 0.1 / total);
    if (M().accel === "cpu" && x.id === "model" && x.tries === 1) x.note = x.p > 0.3 && x.p < 0.45 ? "Connection lost. Trying again in 8 s (2 of 6)" : "";
    if (M().flaky && x.id === "model" && x.tries <= 2 && x.p >= 0.61) {
      x.state = "fail"; x.err = "The internet connection dropped. Check that you're online, then try again. The download picks up where it stopped.";
      x.errKind = "network"; x.errDetail = `ConnectionResetError: [Errno 104] Connection reset by peer at ${fmt(x.gb * x.p)} of ${fmt(x.gb)}`;
      I.log.push(`[${stamp()}] error: ${x.errDetail}`);
      render(); return;
    }
    if (x.p >= 1) { x.state = "done"; I.log.push(`[${stamp()}]   ${x.gb ? "sha256 ok, " : ""}done`); }
    paintInstall();
    setTimeout(tickMock, 100);
  }

  function paintInstall() {
    if (STEPS[S.step].id !== "review" || !S.install) return;
    const body = $("#stepBody"), I = S.install, sig = I.items.map((x) => x.state).join();
    if (body.dataset.sig !== sig || !$("#actionList")) {
      const open = $(".logbox", body)?.open;
      body.innerHTML = VIEWS.review();
      body.dataset.sig = sig;
      if (open) { $(".logbox", body).open = true; const l = $("#log"); l.scrollTop = l.scrollHeight; }
    } else {
      I.items.forEach((x, i) => {
        if (x.state !== "run") return;
        const li = $(`#actionList li[data-i="${i}"]`);
        if (!li) return;
        $(".amt", li).textContent = itemAmount(x);
        const nt = $(".note", li); if (nt) nt.textContent = x.note || "";
        const bar = $(".bar i", li);
        if (bar) bar.style.width = ((x.p || 0) * 100).toFixed(1) + "%";
      });
      const P = installProgress();
      $("#progSteps").textContent = P.steps; $("#progGb").textContent = P.gb;
      $("#progPct").textContent = Math.round(P.frac * 100) + "%"; $("#progEta").textContent = P.eta;
      $("#progBar").style.width = (P.frac * 100).toFixed(1) + "%";
      $("#progBar").parentElement.setAttribute("aria-valuenow", Math.round(P.frac * 100));
      const l = $("#log");
      if (l && Number(l.dataset.n || 0) !== I.log.length) {
        l.innerHTML = logHtml(I.log); l.dataset.n = I.log.length;
        if ($(".logbox", body)?.open) l.scrollTop = l.scrollHeight;
      }
    }
    paintNav();
  }

  // ------------------------------------------------------------------ sidebar: memory plan and download
  const SEG_LABEL = { sys: "System and other apps", weights: "Chat model", kv: "Context and working memory", img: "Image model, while drawing" };
  const SEG_KINDS = ["sys", "weights", "kv", "img", "range"];
  function poolSkeleton(pools) {
    const host = $("#pools"), key = S.machine + ":" + pools.map((p) => p.id).join(",");
    if (host.dataset.key === key) return;
    host.dataset.key = key;
    host.innerHTML = pools.map((p) => `<div class="pool" data-pool="${esc(p.id)}">
      <div class="pool-head"><span class="pool-name">${esc(p.label)}</span><span class="pool-val num"></span></div>
      <div class="track" role="img">${SEG_KINDS.map((k) => `<span class="seg ${k}" data-seg="${k}"></span>`).join("")}<span class="over"></span><span class="cap"></span></div>
      <div class="pool-notes"></div></div>`).join("");
  }
  function paintPool(id, { val, aria, gb, scale, state = "", notes = "", over = 0, titles = {} }) {
    const el = $(`#pools .pool[data-pool="${id}"]`);
    if (!el) return;
    const pct = (x) => (Math.max(0, x) / scale * 100).toFixed(2) + "%";
    el.className = "pool" + (state ? " " + state : "");
    $(".pool-val", el).textContent = val;
    $(".track", el).setAttribute("aria-label", aria);
    for (const k of SEG_KINDS) {
      const s = $(`[data-seg="${k}"]`, el);
      s.style.width = pct(gb[k] || 0);
      s.title = titles[k] || "";
    }
    const cap = $(".cap", el), size = M().pools.find((p) => p.id === id).gb;
    $(".over", el).style.width = pct(over);
    cap.hidden = !(scale > size);
    cap.style.left = pct(size);
    $(".pool-notes", el).innerHTML = notes;
  }
  const legendRow = (k, label, v = "") => `<li><i class="sw ${k}"></i><span class="lg-label">${label}</span>${v ? `<span class="v num">${v}</span>` : ""}</li>`;
  function renderBudget() {
    const mc = M();
    const shared = !mc.pools.some((p) => p.id === "vram");
    poolSkeleton(mc.pools);
    if (!exact()) {
      const { low, high } = rangePlans();
      $("#budgetSub").textContent = "Depends on the models you pick. Exact numbers from the Chat model step.";
      mc.pools.forEach((p, i) => {
        const a = low.L.pools[i].used, b = high.L.pools[i].used, lo = Math.min(a, b), hi = Math.max(a, b), scale = Math.max(p.gb, hi);
        paintPool(p.id, { val: `${fmtRange(lo, hi)} of ${p.gb} GB`, aria: `${p.label}: ${fmtRange(lo, hi)} of ${p.gb} GB`, scale,
          gb: { sys: p.sys, weights: Math.max(0, lo - p.sys), range: Math.max(0, hi - lo) } });
      });
      $("#legend").innerHTML = legendRow("sys", SEG_LABEL.sys) + legendRow("weights", "The smallest setup") + legendRow("range", "Up to what this computer runs well");
      return;
    }
    const L = layout();
    $("#budgetSub").textContent = S.backend === "server" ? "Your model server isn't counted." : shared
      ? `Chat and images share ${mc.pools[0].gb} GB. Peak use, while chatting and drawing.` : "Peak use, while chatting and drawing.";
    L.pools.forEach((p) => {
      const scale = Math.max(p.gb, p.used);
      const gb = {}, titles = {};
      for (const s of p.segs) { gb[s.k] = (gb[s.k] || 0) + s.gb; titles[s.k] = `${SEG_LABEL[s.k]}: ${fmt(gb[s.k])}`; }
      const n = (cls, text) => `<p class="pool-note${cls ? " " + cls : ""}">${cls ? ico("alert") : ""}<span>${text}</span></p>`;
      let note = "";
      if (p.state === "no") note = n("bad", `${fmt(-p.free)} too much. Pick a smaller quantization, less context, or fewer chats at once.`);
      else if (p.state === "tight") note = p.id === "vram"
        ? n("warn", `Only ${fmt(p.free)} to spare on the GPU. Long chats with images attached could run out.`)
        : n("warn", `Only ${fmt(p.free)} to spare. Fine for chatting; other big apps may slow things down.`);
      if (p.id === "ram" && L.mode === "offload") note += n("", "Part of the model sits in RAM. Answers come about a third slower.");
      if (p.id === "ram" && L.mode === "slow") note += n("warn", "Part of the model runs on the processor. Answers come several times slower.");
      if (p.id === "ram" && L.imgWhere === "ram") note += n("", "The image model doesn't fit beside the chat model on the GPU, so ComfyUI keeps part of it in RAM.");
      paintPool(p.id, { val: `${fmt(Math.max(0, p.used))} of ${p.gb} GB`, aria: `${p.label}: ${fmt(p.used)} of ${p.gb} GB planned`,
        scale, gb, titles, over: Math.max(0, -p.free), state: p.state === "ok" ? "" : p.state, notes: note });
    });
    const sum = (k) => L.pools.reduce((s, p) => s + p.segs.filter((x) => x.k === k).reduce((a, x) => a + x.gb, 0), 0);
    const free = L.pools.reduce((s, p) => s + Math.max(0, p.free), 0);
    $("#legend").innerHTML = ["sys", "weights", "kv", "img"].filter((k) => sum(k) > 0).map((k) => legendRow(k, SEG_LABEL[k], fmt(sum(k)))).join("")
      + (free > 0 ? legendRow("free", "Free", fmt(free)) : "");
  }

  function renderDownload() {
    const mc = M();
    let big, rows;
    if (!exact()) {
      const { low, high } = rangePlans();
      big = fmtRange(Math.min(low.dl, high.dl), Math.max(low.dl, high.dl)).replace("about ", "");
      rows = [["Free disk", fmtDisk(mc.disk)], ["Exact size", "from the Chat model step"]];
    } else {
      const dl = downloadGb();
      big = fmt(dl);
      rows = [["Free disk now", fmtDisk(mc.disk)], ["Free afterwards", fmtDisk(Math.max(0, mc.disk - dl))],
        ...(dl > 0 ? [["At 400 Mbit/s", `about ${Math.max(1, Math.round(dl * 8 / 0.4 / 60))} min`]] : [])];
    }
    $("#dlBig").textContent = big;
    $("#dlBig").classList.toggle("approx", !exact());
    $("#dlRows").innerHTML = rows.map(([k, v]) => `<dt>${esc(k)}</dt><dd class="num">${esc(v)}</dd>`).join("");
  }

  // ------------------------------------------------------------------ navigation and validation
  function blocker() {
    const id = STEPS[S.step].id;
    if (id === "access") {
      if (S.access === "cloudflare" && !publicUrl()) return "Enter the public address, such as https://chat.example.com.";
      if (S.access === "cloudflare" && !S.cfTested) return "Fill in the team domain and AUD tag, then press Test.";
      if (S.access === "tailscale" && !has("tailscale")) return "Install and sign in to Tailscale, then click Check again.";
    }
    if (id === "chat") {
      if (S.backend === "server" && !S.serverTested) return "Enter your server's address and press Test.";
      if (S.backend === "managed" && S.model === "custom" && !S.customTested) return "Enter a Hugging Face repo and press Check.";
      if (S.backend === "managed" && fitOf(S.quant) === "no") return "That quantization doesn't fit. Pick one marked Fits or Tight.";
    }
    if (id === "images" && S.wantImages) {
      if (!selectedImages().length) return "Pick at least one image model, or choose Not now.";
      const need = selectedImages().filter((im) => im.terms && !S.licenses.has(im.id));
      if (need.length) return `Accept the license for ${need.map((im) => im.name).join(" and ")}, or untick it.`;
      if (selectedImages().some(needsHf) && S.hfToken.length < 8) return "Paste a Hugging Face token for the gated models.";
      if (usesComfy() && !S.comfy) return "Choose where ComfyUI runs.";
      if (usesComfy() && S.comfy === "folder" && !S.comfyDirTested) return "Enter your ComfyUI folder and press Check.";
      if (usesDt() && S.dt === "path" && !S.dtPathTested) return "Enter the path to draw-things-cli and press Check.";
      if (usesComfy() && S.comfy === "url" && !S.comfyTested) return "Enter ComfyUI's address and press Test.";
    }
    if (id === "extras") {
      if (S.code && S.codeHarness === "custom") {
        if (!/^[a-z0-9][a-z0-9-]{0,31}$/.test((S.customAgentId || "").trim()) || ["native", "qwen", "claude"].includes((S.customAgentId || "").trim())) {
          return "Enter a lowercase id for your custom harness (letters, numbers, hyphens).";
        }
        if (!(S.customAgentCmd || "").trim()) return "Enter the command to launch your custom ACP harness.";
      }
      if (S.search === "brave" && S.braveKey.length < 8) return "Paste your Brave Search API key, or pick another search.";
      if (S.search === "searxng" && !has("docker") && !/^https?:\/\//.test(S.searxUrl)) return "Install Docker, or enter the address of a SearXNG you run.";
    }
    if (id === "review" && M().disk > 0 && downloadGb() > M().disk - 5) return `Not enough free disk space. This needs ${fmt(downloadGb())} and ${fmtDisk(M().disk)} is free.`;
    return "";
  }

  const installRunning = () => !!S?.install &&!S.install.items.some((x) => x.state === "fail") && S.install.items.some((x) => x.state !== "done");
  function paintNav() {
    const id = STEPS[S.step].id, b = blocker();
    const installing = id === "review" && S.install && S.install.items.some((x) => x.state !== "done");
    const installed = id === "review" && S.install && !installing;
    const navOff = id === "done" || (id === "machine" && !(S.custom || TECH)) || (S.express && id === "review");
    const sideOff = id === "done" || S.express || (id === "machine" && !(S.custom || TECH));
    $("#stepNav").hidden = navOff;
    $("#side").hidden = sideOff;
    // Simple view on the Express path: no step rail either, just the one task on screen
    const railOff = !TECH && !S.custom && (id === "done" || S.express || id === "machine");
    document.body.dataset.rail = railOff ? "off" : "on";
    document.body.dataset.step = id;
    document.body.dataset.side = sideOff ? "off" : "on";
    document.body.dataset.nav = navOff ? "off" : "on";
    $("#back").hidden = S.step === 0 || !!S.install;
    $("#next").textContent = id === "review" ? (installed ? "Finish" : installing ? "Installing…" : "Install") : "Continue";
    $("#next").disabled = !!b || installing;
    $("#navNote").textContent = installing && S.install.items.some((x) => x.state === "fail") ? "One step needs a retry." : b;
    const back = $("#backToApp");
    if (back) back.hidden = installRunning();
    if (S.express && installed && !S.autoDone) {
      S.autoDone = setTimeout(() => { S.autoDone = 0; if (STEPS[S.step].id === "review") go(6); }, 1500);
    }
  }

  function renderSteps() {
    $("#stepList").innerHTML = STEPS.map((s, i) => {
      const cur = i === S.step, done = i < S.step || (s.id === "review" && S.install && S.install.items.every((x) => x.state === "done"));
      const locked = i > S.maxStep || (S.install && s.id !== "done" && s.id !== "review");
      return `<li class="${done ? "done" : ""}"><button type="button" data-goto="${i}" ${cur ? 'aria-current="step"' : ""} ${locked ? "disabled" : ""}>
        <span class="n num">${done && !cur ? ico("check") + `<span class="sr-only">Done: </span>` : i + 1}</span><span class="t">${s.title}</span></button></li>`;
    }).join("");
    const installed = S.install && S.install.items.every((x) => x.state === "done");
    const settingUp = S.express && S.install && STEPS[S.step].id === "review" && !installed;
    $("#stepsMobile").innerHTML = `<span class="sm-text">${settingUp ? `<b>Setting up…</b>` : `<span class="num">Step ${S.step + 1} of ${STEPS.length}</span> · <b>${STEPS[S.step].title}</b>`}</span>
      <span class="sm-line">${STEPS.map((s, i) => `<i class="${i < S.step || (s.id === "review" && installed) ? "done" : i === S.step ? "cur" : ""}"></i>`).join("")}</span>`;
    $("#topWhere").textContent = M().name;
    $("#topWhere").title = M().name;
  }

  // The done screen's arrival: the doorway mark settles in, its check pops, then the words and the button
  // follow. (The slow grey-to-dawn colour change of the mark is an authored moment and stays in CSS: dawn-up.)
  function doneArrival(body) {
    const img = $(".done-door img", body), check = $(".done-check", body);
    const words = [$(".done-hero .display.hero", body), $(".done-hero .lead", body), $(".done-go", body)].filter(Boolean);
    Anim.enter(img, "modal");
    if (check && !Anim.reduced() && check.animate && typeof Anim.spring === "function") {
      // scale .4 to 1 with a small overshoot, after .4s: a native animation on `scale` / `opacity` (nothing left inline)
      const { ms, frames } = Anim.spring({ visualDuration: .4, bounce: .3 });
      check.animate(frames.map(([offset, p]) => ({ offset, scale: .4 + .6 * p, opacity: Math.min(1, p), easing: "linear" })), { duration: ms, delay: 400, fill: "backwards" });
    }
    return Anim.stagger(words, "item", { each: .08, delay: .5 });
  }

  function render(enter = false, dir = 0) {
    renderSteps();
    const body = $("#stepBody");
    const focusId = document.activeElement?.id;
    const logOpen = !enter && $(".logbox", body)?.open;
    body.innerHTML = VIEWS[STEPS[S.step].id]();
    delete body.dataset.sig;
    if (logOpen && $(".logbox", body)) { $(".logbox", body).open = true; const l = $("#log"); l.scrollTop = l.scrollHeight; }
    S.reveal = null;
    // Motion: only a step change the person made (go) carries a direction; the first paint, a restart and
    // every live re-render of the same step draw without any.
    if (dir) {
      Anim.enter(body, "slideX", { dir: dir > 0 ? "right" : "left" });   // forward comes in from the right, back from the left
      if (STEPS[S.step].id === "done") doneArrival(body);
    }
    if (focusId && !enter) $("#" + CSS.escape(focusId))?.focus();
    renderBudget();
    renderDownload();
    paintNav();
  }

  function go(i) {
    if (i > 0 && !S.express) S.custom = true;
    const dir = Math.sign(i - S.step);   // forward +1, back -1, same step 0 (no motion)
    S.step = i; S.maxStep = Math.max(S.maxStep, i);
    render(true, dir);
    $("#pane").focus({ preventScroll: true });
    const smooth = matchMedia("(prefers-reduced-motion: reduce)").matches ? "auto" : "smooth";
    $("#pane").scrollTo({ top: 0, behavior: "auto" });
    window.scrollTo({ top: 0, behavior: smooth });
  }

  // ------------------------------------------------------------------ live API helpers
  async function apiPost(url, payload) {
    const r = await fetch(url, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload || {}),
    });
    return r.json();
  }

  async function runTest(kind, payload, okKey, msgKey, errKey, onOk) {
    S[okKey] = false; S[errKey] = "";
    $("#navNote").textContent = "Checking…";
    if (!LIVE) {
      setTimeout(() => { S[okKey] = true; S[msgKey] = "Verified"; if (onOk) onOk({}); render(); }, 450);
      return;
    }
    try {
      const res = await apiPost("/api/setup/test", { kind, ...payload });
      if (res.ok) {
        S[okKey] = true; S[msgKey] = res.message || "Verified"; S[errKey] = "";
        if (onOk) onOk(res);
      } else {
        S[okKey] = false; S[errKey] = res.message || "Check failed.";
      }
    } catch (e) {
      S[okKey] = false; S[errKey] = e.message;
    }
    render();
  }

  // ------------------------------------------------------------------ events
  const stepBody = $("#stepBody");
  stepBody.addEventListener("change", (e) => {
    const t = e.target, k = t.dataset.k;
    if (t.dataset.lic) { t.checked ? S.licenses.add(t.dataset.lic) : S.licenses.delete(t.dataset.lic); paintNav(); return; }
    if (!k) return;
    if (k === "img") { if (t.checked) { S.images.add(t.value); S.reveal = t.value; } else S.images.delete(t.value); refit(); }
    else if (k === "wantImages") { S.wantImages = t.value === "yes"; if (S.wantImages && !selectedImages().length) { const im = IMAGE_MODELS.find((x) => variant(x) && !x.terms && !needsHf(x)); if (im) S.images.add(im.id); } refit(); }
    else if (t.type === "checkbox") {
      S[k] = t.checked;
      if (k === "vision") S.visionTouched = true;
      if (k === "vision" || k === "lora" || k === "useLocal") refit();
      if (k === "lora" && !S.searchTouched) S.search = loraOn() ? "searxng" : "builtin";
    }
    else if (k === "ctx" || k === "parallel") { S[k] = Number(t.value); S.ctxTouched = true; refit(); }
    else if (k === "quant") { S.quant = t.value; S.quantTouched = true; }
    else if (k === "model") { S.model = t.value; S.quantTouched = false; S.lora = S.lora && chatModel().lora; if (!S.visionTouched) S.vision = !!chatModel().vision; refitAll(); }
    else if (k === "backend") { S.backend = t.value; refit(); }
    else if (k === "search") { S.search = t.value; S.searchTouched = true; }
    else if (k === "engineUse") {
      // per engine: "pin" | "exclude"; "auto" (the default) is stored as no entry. One pin at a time.
      const use = { ...(S.engineUse || {}) }, id = t.dataset.eid;
      if (t.value === "auto") delete use[id];
      else { if (t.value === "pin") for (const o of Object.keys(use)) if (use[o] === "pin") delete use[o]; use[id] = t.value; }
      S.engineUse = use;
    }
    else S[k] = t.value;
    render();
    if (t.id) $("#" + CSS.escape(t.id))?.focus();
    else stepBody.querySelector(`input[data-k="${k}"][value="${CSS.escape(t.value)}"]`)?.focus();
  });

  stepBody.addEventListener("input", (e) => {
    const k = e.target.dataset.text;
    if (!k) return;
    S[k] = e.target.value;
    if (k === "cfDomain" || k === "cfAud") { S.cfTested = false; S.cfErr = ""; }
    if (k === "serverUrl" || k === "serverKey") { S.serverTested = false; S.serverErr = ""; }
    if (k === "comfyUrl") { S.comfyTested = false; S.comfyErr = ""; }
    if (k === "comfyDir") { S.comfyDirTested = false; S.comfyDirErr = ""; }
    if (k === "dtPath") { S.dtPathTested = false; S.dtErr = ""; }
    if (k === "customRepo") { S.customTested = false; S.customErr = ""; }
    paintNav(); renderDownload();
  });

  stepBody.addEventListener("toggle", (e) => {
    const k = e.target.dataset?.howto;
    if (k) e.target.open ? S.openHowto.add(k) : S.openHowto.delete(k);
  }, true);

  stepBody.addEventListener("click", (e) => {
    const c = e.target.closest("[data-copy]");
    if (c) {
      navigator.clipboard?.writeText(c.dataset.copy).then(() => { c.textContent = "Copied"; setTimeout(() => { c.textContent = "Copy"; }, 1400); }, () => {});
      return;
    }
    const a = e.target.closest("[data-act]");
    if (a) act(a.dataset.act, a);
    const g = e.target.closest("[data-goto]");
    if (g) { e.preventDefault(); go(Number(g.dataset.goto)); }
  });

  async function act(name, el) {
    if (name === "express" || name === "express-ollama") {
      const ex = expressSummary();
      const chosen = (name === "express-ollama" && ex.ollama) ? ex.ollama.choices : ex.choices;
      if (chosen.tooSmall) return; // nothing fits: the card explains the alternatives instead
      applyChoices(chosen);
      S.express = true; setExpressFlag(true);
      S.maxStep = 5;
      go(5);
      startInstall();
      return;
    }
    if (name === "express-again") { startInstall(); return; }
    if (name === "leave-express") { S.express = false; S.cpuOnly = false; S.install = null; S.installErr = ""; S.diskErr = false; setExpressFlag(false); go(1); return; }
    if (name === "toggle-details") { S.showDetails = !showDet(); render(); return; }
    if (name === "copy-log") {
      const I = S.install;
      const txt = [`Shiel setup details`, ...I.items.map((x) => `${x.state}: ${x.what}${x.err ? ` | ${x.err}` : ""}${x.errDetail ? ` | ${x.errDetail}` : ""}`), "", ...I.log].join("\n");
      try { await navigator.clipboard.writeText(txt); S.copied = true; } catch (_) { S.copied = false; $("#navNote").textContent = "Couldn't copy. Open the details and select the log instead."; }
      render();
      return;
    }
    if (name === "express-recheck") {
      S.checkingAgain = true; S.installErr = ""; S.diskErr = false; render();
      try {
        if (LIVE) {
          try { await apiPost("/api/setup/recheck", { what: "all" }); } catch (_) {}
          const r = await fetch("/api/setup/state", { cache: "no-store" });
          if (r.ok) {
            const data = await r.json();
            if (data.probe) { MACHINES.live = data.probe; LIVE_EXPRESS = data.express || null; LIVE_EXPRESS_OLLAMA = data.expressOllama || null; LIVE_TIERS = data.expressTiers || null; }
          }
        } else await new Promise((r) => setTimeout(r, 600));
      } catch (_) {}
      S.checkingAgain = false; render();
      return;
    }
    if (name === "browse") {
      const k = el.dataset.k, kind = el.dataset.kind;
      el.disabled = true;
      try {
        const picked = await Browse.pick({ kind, title: kind === "file" ? "Choose a file" : "Choose a folder", start: S[k] || "" });
        const inp = $("#f-" + k);
        if (picked && inp) { inp.value = picked; inp.dispatchEvent(new Event("input", { bubbles: true })); inp.focus(); }
      } catch (e) { $("#navNote").textContent = e.message || "Couldn't open the file chooser."; }
      finally { el.disabled = false; }
      return;
    }
    if (name === "recheck") {
      const k = el.dataset.what;
      S.checking = k; render();
      if (LIVE) {
        try {
          const data = await apiPost("/api/setup/recheck", { what: k });
          if (data.probe) {
            MACHINES.live = data.probe;
            LIVE_EXPRESS = data.express;
            LIVE_EXPRESS_OLLAMA = data.expressOllama;
            LIVE_TIERS = data.expressTiers || null;
          }
        } catch (_) {}
        S.checking = "";
        render();
      } else {
        setTimeout(() => {
          S.checking = ""; S.fixed.add(k);
          if (k === "rocm" && !S.comfy) S.comfy = "install";
          render();
        }, 700);
      }
      return;
    }
    if (name === "cftest") runTest("cloudflare", { domain: S.cfDomain, aud: S.cfAud }, "cfTested", "cfMsg", "cfErr");
    if (name === "servertest") runTest("server", { url: S.serverUrl, key: S.serverKey }, "serverTested", "serverMsg", "serverErr", (res) => {
      if (res.models && res.models[0]) S.serverModel = res.models[0];
    });
    if (name === "comfytest") runTest("comfy_url", { url: S.comfyUrl }, "comfyTested", "comfyMsg", "comfyErr");
    if (name === "comfydir") runTest("comfy_dir", { dir: S.comfyDir }, "comfyDirTested", "comfyDirMsg", "comfyDirErr");
    if (name === "dtpath") runTest("dt_path", { path: S.dtPath }, "dtPathTested", "dtMsg", "dtErr");
    if (name === "uselocal") {
      const e = localGguf().find((x) => x.path === el.dataset.path);
      if (!e) return;
      const q = entryQuant(e) || "Q4_K_M";
      if (e.repo && e.repo.includes("/")) {
        // A known Hugging Face repo: read its files and header, then select this quant.
        S.customRepo = e.repo; S.pendingLocalQuant = q; S.customModel = null;
        return act("hftest");
      }
      const Q = QUANTS.find((x) => x.q === q) || QUANTS[3], gb = (e.sizeBytes || 0) / GiB;
      const slug = norm(e.name || baseName(e.path)).slice(0, 40) || "local-model";
      S.customRepo = ""; S.customErr = "";
      S.customModel = { id: slug, name: e.name || baseName(e.path), display_name: e.name || baseName(e.path), repo: "",
        params: gb ? Math.round(gb * 8 / Q.bpw * 10) / 10 : 8, moe: false, vision: false, lora: false, kvKB: 64, gguf: null,
        files: { [q]: { gb } }, localPath: e.path, localBytes: e.sizeBytes || 0, localQuant: q, localSource: e.source || "" };
      S.customTested = true; S.customMsg = `Using ${e.name || baseName(e.path)}, nothing to download`;
      S.quant = q; S.quantTouched = true; S.useLocal = true;
      refitAll();
      render();
      // Read the file's own GGUF header for exact context memory (the repo check reads local paths too).
      if (LIVE) {
        try {
          const res = await apiPost("/api/setup/test", { kind: "hf_repo", repo: String(e.path).replace(/\\/g, "/") });
          const cm = S.customModel;
          if (res.ok && res.gguf && cm && cm.localPath === e.path) {
            cm.gguf = res.gguf; cm.kvKB = res.gguf.kvKB; cm.moe = !!res.gguf.moe;
            if (res.gguf.params) cm.params = res.gguf.params;
            refitAll(); render();
          }
        } catch (_) {}
      }
      return;
    }
    if (name === "hftest") runTest("hf_repo", { repo: S.customRepo, token: S.hfToken }, "customTested", "customMsg", "customErr", (res) => {
      if (res.repo) {
        const slug = res.repo.split("/").pop().toLowerCase().replace(/[^a-z0-9-]+/g, "-");
        const g = res.gguf || null;
        S.customModel = { id: slug, name: res.repo, display_name: res.repo.split("/").pop(), repo: res.repo,
          params: g?.params || 12, moe: !!g?.moe, vision: !!res.vision, lora: false, kvKB: g ? g.kvKB : 64, gguf: g, files: res.quants || {} };
        S.quantTouched = false;
        refitAll();
        // Picked from the local list: select the quant that's already on disk.
        if (S.pendingLocalQuant && S.customModel.files[S.pendingLocalQuant]) { S.quant = S.pendingLocalQuant; S.quantTouched = true; S.useLocal = true; }
        S.pendingLocalQuant = "";
      }
    });
    if (name === "relaunch") {
      try { await apiPost("/_desktop/setup/launch", {}); } catch (_) {}
      setTimeout(() => location.reload(), 2500);
      return;
    }
    if (name === "open-embedded") {
      try {
        const url = webUrl();
        await apiPost("/_desktop/setup/complete", url ? { url, server_url: url } : { server_url: "http://127.0.0.1:8090" });
      } catch (_) {}
      location.href = "/";
      return;
    }
    if (name === "retry") {
      const idx = Number(el.dataset.i);
      S.fails[idx] = (S.fails[idx] || 0) + 1; S.copied = false;
      if (LIVE) {
        const res = await apiPost("/api/setup/retry", { index: idx });
        if (res.snapshot) applySnapshot(res.snapshot);
        render();
        connectSSE();
      } else {
        const x = S.install.items[idx];
        x.state = "run"; x.tries++; S.install.log.push(`[${stamp()}] retrying from ${fmt(x.gb * x.p)}`);
        render(); tickMock();
      }
    }
  }

  $("#stepList").addEventListener("click", (e) => { const g = e.target.closest("[data-goto]"); if (g && !g.disabled) go(Number(g.dataset.goto)); });
  $("#back").addEventListener("click", () => go(Math.max(0, S.step - 1)));
  $("#next").addEventListener("click", () => {
    if (STEPS[S.step].id === "review" && !S.install) { startInstall(); return; }
    go(Math.min(STEPS.length - 1, S.step + 1));
  });

  // ------------------------------------------------------------------ boot (live vs prototype)
  async function boot() {
    const qs = new URLSearchParams(location.search);
    EMBEDDED = qs.get("embedded") === "1" || Boolean(window.__TAURI_INTERNALS__);
    if (EMBEDDED) {
      document.body.classList.add("embedded");
      if (/Mac/i.test(navigator.platform || navigator.userAgent)) document.body.classList.add("platform-macos");
      const top = $(".top");
      if (top) top.setAttribute("data-tauri-drag-region", "deep");
      if (top && !$("#backToApp")) {
        const backBtn = document.createElement("button");
        backBtn.id = "backToApp";
        backBtn.type = "button";
        backBtn.className = "btn-ground-quiet";
        backBtn.innerHTML = `${ico("back")}<span>Back to Shiel</span>`;
        // the label is hidden at the narrowest widths (setup.css); tooltip.js shows the tip only then
        backBtn.setAttribute("aria-label", "Back to Shiel");
        backBtn.dataset.tooltip = "Back";
        backBtn.addEventListener("click", () => { location.href = "/"; });
        backBtn.hidden = installRunning();
        top.append(backBtn);
      }
      document.addEventListener("click", (e) => {
        const a = e.target.closest?.("a[href]");
        if (!a) return;
        const href = a.getAttribute("href") || "";
        if (/^https?:\/\//i.test(href) && !href.startsWith(location.origin)) {
          e.preventDefault();
          apiPost("/_desktop/open-external", { url: href }).catch(() => {});
        }
      });
    }
    const forceProto = qs.get("prototype") === "1" || location.protocol === "file:";
    if (!forceProto) {
      try {
        const r = await fetch("/api/setup/state", { cache: "no-store" });
        if (r.ok) {
          const data = await r.json();
          if (data.live && data.probe) {
            LIVE = true;
            CURRENT_ACCESS = data.currentAccess || null;
            if (window.Browse) {
              Browse.useBase("/api/setup/browse");
              Browse.available().then((ok) => { if (ok) { CAN_BROWSE = true; render(); } });
            }
            MACHINES.live = data.probe;
            // the Unfiltered switch needs a downloadable adapter (catalog "lora_adapter"; setup_plan.lora_adapter)
            if (data.catalog?.chat_models) CHAT_MODELS = data.catalog.chat_models.map((m) => ({ ...m, lora: !!(m.lora && m.lora_adapter?.repo && m.lora_adapter?.file) }));
            if (data.catalog?.quants) QUANTS = data.catalog.quants;
            if (data.catalog?.context_sizes) CTX = Array.from(new Set([MIN_CTX_K, ...data.catalog.context_sizes.map(Number).filter((k) => k >= MIN_CTX_K)])).sort((a, b) => a - b);
            if (data.catalog?.image_models) IMAGE_MODELS = data.catalog.image_models;
            if (data.catalog?.inference_engines) INFERENCE_ENGINES = data.catalog.inference_engines;
            OMLX = data.catalog?.omlx || null;
            LIVE_EXPRESS = data.express || null;
            LIVE_EXPRESS_OLLAMA = data.expressOllama || null;
            LIVE_TIERS = data.expressTiers || null;
            fresh("live");
            if (data.draft) applyChoices(data.draft); else startFromExpress();
            if (data.install) {
              applySnapshot(data.install);
              S.step = S.maxStep = 5;
              let flag = null; try { flag = localStorage.getItem("shielSetupExpress"); } catch (_) {}
              S.express = flag === "1" || (flag === null && EMBEDDED && !data.draft);
              if (data.install.running) connectSSE();
            }
            render(true);
            return;
          }
        }
      } catch (_) {}
      // The setup service didn't answer: say so instead of falling into the mock preview
      const pane = $("#pane");
      if (pane) {
        pane.innerHTML = `<div class="pane-col setup-unreachable"><h2 class="title">Can't reach the setup service</h2>
          ${EMBEDDED ? `<p>Setup isn't running. Press Try again to restart it.</p>`
            : `<p>Shiel's setup wizard runs on this computer. Start it with <code>shiel setup</code> (or reopen Shiel Desktop), then try again.</p>`}
          <button type="button" class="btn-ground btn-lg" id="setupRetry">Try again</button></div>`;
        $("#setupRetry").addEventListener("click", async (e) => {
          if (!EMBEDDED) { location.reload(); return; }
          e.currentTarget.disabled = true; e.currentTarget.textContent = "Starting…";
          try { await apiPost("/_desktop/setup/launch", {}); } catch (_) {}
          setTimeout(() => location.reload(), 2500);
        });
      }
      return;
    }

    // Prototype preview mode (?prototype=1, or opened as a file)
    const protoBar = $("#protoBar");
    if (protoBar) protoBar.hidden = false;
    const pick = $("#machinePick");
    pick.innerHTML = Object.entries(MACHINES).map(([k, m]) => `<option value="${k}">${esc(m.name)} (${esc(m.os)})</option>`).join("");
    pick.addEventListener("change", () => { fresh(pick.value); render(true); });
    $("#restart").addEventListener("click", () => { fresh(S.machine); render(true); });
    fresh(qs.get("machine") in MACHINES ? qs.get("machine") : "mac");
    pick.value = S.machine;
    S.step = S.maxStep = Math.min(STEPS.length - 2, Math.max(0, Number(qs.get("step")) || 0));
    render(true);
  }

  // Simple / Technical toggle in the header, and the other open Shiel pages
  $("#viewToggle")?.addEventListener("click", (e) => {
    const b = e.target.closest("button[data-view]");
    if (b) { if (S) S.showDetails = null; setView(b.dataset.view === "technical"); }
  });
  window.addEventListener("storage", (e) => { if (e.key === VIEW_KEY) { if (S) S.showDetails = null; setView(readView(), false); } });
  setView(TECH, false);
  // one "While you wait" tip at a time
  setInterval(() => {
    const t = $("#waitTip");
    if (!t || !S) return;
    S.tipI = (S.tipI || 0) + 1;
    t.innerHTML = `<b>While you wait</b> ${esc(WAIT_TIPS[S.tipI % WAIT_TIPS.length])}`;
  }, 12000);

  // spring the setup disclosures open and closed (static/disclose.js)
  window.Disclose?.register(".howto");
  window.Disclose?.register(".logbox");

  boot();
})();
