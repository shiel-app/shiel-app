use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};
use std::fs;
use std::path::{Path, PathBuf};

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct DesktopConfig {
    /// Configured Shiel server origin (e.g. "http://127.0.0.1:8090" or "https://chat.example.com").
    #[serde(default)]
    pub server_url: String,
    /// Last known authenticated account email ("local" when Cloudflare Access is off).
    #[serde(default)]
    pub account_email: Option<String>,
    /// Persisted Cookie header value for remote auth (e.g. Cloudflare Access CF_Authorization).
    #[serde(default)]
    pub cookie_header: Option<String>,
    /// Maximum local media/attachment cache size in MiB.
    #[serde(default = "default_blob_cache_mb")]
    pub blob_cache_mb: u64,
    /// Background sync interval in seconds.
    #[serde(default = "default_sync_interval_secs")]
    pub sync_interval_secs: u64,
    /// Epoch milliseconds of the last completed background sync.
    #[serde(default)]
    pub last_sync_at: Option<i64>,
    /// Look for a newer Shiel in the background (never installs on its own). See `updater.rs`.
    #[serde(default = "default_true")]
    pub auto_check_updates: bool,
}

fn default_true() -> bool {
    true
}

fn default_blob_cache_mb() -> u64 {
    2048
}

fn default_sync_interval_secs() -> u64 {
    120
}

impl Default for DesktopConfig {
    fn default() -> Self {
        Self {
            server_url: String::new(),
            account_email: None,
            cookie_header: None,
            blob_cache_mb: default_blob_cache_mb(),
            sync_interval_secs: default_sync_interval_secs(),
            last_sync_at: None,
            auto_check_updates: true,
        }
    }
}

/// True when a scheme-less server address names the loopback host itself (`localhost`, `127.x.x.x`,
/// `[::1]`), judged on the whole host and not a prefix, so `localhost.example.com` stays https.
fn bare_host_is_loopback(input: &str) -> bool {
    let authority = input.split(['/', '?', '#']).next().unwrap_or("");
    let authority = authority.rsplit('@').next().unwrap_or("");
    let host = if let Some(rest) = authority.strip_prefix('[') {
        match rest.split_once(']') {
            Some((h, tail)) if tail.is_empty() || tail.starts_with(':') => h,
            _ => return false,
        }
    } else {
        authority.split(':').next().unwrap_or("")
    };
    let host = host.to_ascii_lowercase();
    if host == "localhost" || host == "::1" {
        return true;
    }
    host.parse::<std::net::Ipv4Addr>().map(|ip| ip.is_loopback()).unwrap_or(false)
}

impl DesktopConfig {
    pub fn normalize_url(raw: &str) -> Result<String, String> {
        let trimmed = raw.trim();
        if trimmed.is_empty() {
            return Err("Enter a server URL (for example http://127.0.0.1:8090 or https://chat.example.com).".into());
        }
        let with_scheme = if trimmed.starts_with("http://") || trimmed.starts_with("https://") {
            trimmed.to_string()
        } else if bare_host_is_loopback(trimmed) {
            format!("http://{trimmed}")
        } else {
            format!("https://{trimmed}")
        };
        let parsed = url::Url::parse(&with_scheme).map_err(|_| "That doesn't look like a valid URL.".to_string())?;
        if parsed.scheme() != "http" && parsed.scheme() != "https" {
            return Err("Server URL must start with http:// or https://.".into());
        }
        if parsed.host_str().is_none() {
            return Err("Server URL is missing a hostname.".into());
        }
        Ok(parsed.origin().ascii_serialization())
    }

    pub fn namespace_key(&self) -> String {
        let origin = if self.server_url.is_empty() {
            "unconfigured"
        } else {
            self.server_url.as_str()
        };
        let account = self
            .account_email
            .as_deref()
            .map(str::trim)
            .filter(|s| !s.is_empty())
            .unwrap_or("local")
            .to_lowercase();
        let mut hasher = Sha256::new();
        hasher.update(origin.as_bytes());
        hasher.update(b"|");
        hasher.update(account.as_bytes());
        hex::encode(hasher.finalize())[..16].to_string()
    }

    /// Identify the authenticated account and current session for the local Code process.
    /// A missing account is not a local account: wait for authentication to identify it.
    pub fn local_code_identity(&self) -> Option<(String, String)> {
        let account = self.account_email.as_deref()?.trim();
        if account.is_empty() || self.server_url.is_empty() { return None; }
        let namespace = self.namespace_key();
        let mut hash = Sha256::new();
        hash.update(namespace.as_bytes());
        hash.update(b"\0");
        hash.update(self.cookie_header.as_deref().unwrap_or("").as_bytes());
        Some((namespace, hex::encode(hash.finalize())))
    }

    pub fn load(data_dir: &Path) -> Self {
        let path = data_dir.join("desktop.json");
        match fs::read_to_string(&path) {
            Ok(raw) => serde_json::from_str(&raw).unwrap_or_default(),
            Err(_) => Self::default(),
        }
    }

    pub fn save(&self, data_dir: &Path) -> Result<(), String> {
        fs::create_dir_all(data_dir).map_err(|e| format!("create data dir: {e}"))?;
        let path = data_dir.join("desktop.json");
        let tmp = data_dir.join("desktop.json.tmp");
        let body = serde_json::to_string_pretty(self).map_err(|e| format!("serialize config: {e}"))?;
        fs::write(&tmp, body).map_err(|e| format!("write config: {e}"))?;
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            let _ = fs::set_permissions(&tmp, fs::Permissions::from_mode(0o600));
        }
        fs::rename(&tmp, &path).map_err(|e| format!("commit config: {e}"))?;
        Ok(())
    }

    pub fn mirror_dir(&self, data_dir: &Path) -> PathBuf {
        data_dir.join("mirrors").join(self.namespace_key())
    }

    /// True when the configured server runs on this same computer (a loopback address). The tray
    /// hides "Sync Now" then: the app and the server share one copy of the data.
    pub fn server_is_local(&self) -> bool {
        match url::Url::parse(&self.server_url).ok().and_then(|u| u.host_str().map(str::to_lowercase)) {
            Some(h) => matches!(h.as_str(), "127.0.0.1" | "localhost" | "[::1]" | "::1"),
            None => false,
        }
    }
}

#[cfg(test)]
mod tests {
    use super::DesktopConfig;

    #[test]
    fn bare_addresses_use_http_only_for_real_loopback() {
        for (input, want) in [
            ("localhost:8090", "http://localhost:8090"),
            ("127.0.0.1:8090", "http://127.0.0.1:8090"),
            ("127.0.0.1", "http://127.0.0.1"),
            ("[::1]:8090", "http://[::1]:8090"),
            ("localhost.example.com", "https://localhost.example.com"),
            ("localhost-nas.example.org", "https://localhost-nas.example.org"),
            ("127.0.0.1.nip.io", "https://127.0.0.1.nip.io"),
            ("localhost@evil.example.com", "https://evil.example.com"),
            ("example.com", "https://example.com"),
        ] {
            assert_eq!(DesktopConfig::normalize_url(input).unwrap(), want, "{input}");
        }
    }

    #[test]
    fn loopback_servers_are_local() {
        for (url, local) in [
            ("http://127.0.0.1:8090", true),
            ("http://127.0.0.1:8093", true),
            ("http://localhost:8090", true),
            ("http://[::1]:8090", true),
            ("https://chat.example.com", false),
            ("http://192.168.1.20:8090", false),
            ("http://127.0.0.1.example.com", false),
            ("", false),
        ] {
            let cfg = DesktopConfig { server_url: url.into(), ..Default::default() };
            assert_eq!(cfg.server_is_local(), local, "{url}");
        }
    }
}
