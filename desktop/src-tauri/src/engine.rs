//! Starts (or finds) the local Lite engine and talks to it.
//!
//! The installer bundles the engine as a sidecar named `orca-engine` next to
//! this binary. In development, when no sidecar is bundled, `orca` from PATH
//! is used instead.
//!
//! Lifetime: the engine is started with `--exit-with-stdin` and a pipe on its
//! stdin that this process never writes to. When the app exits for any reason
//! (quit, crash, force-quit) the OS closes the pipe and the engine stops, so
//! it can't linger on the port and be reused after an update.
//!
//! Trust: before the app sends the engine its key, the engine must answer a
//! random challenge with an HMAC keyed by the per-launch secret `orca up`
//! wrote to engine.json (0600). Another program on the port can't. This runs
//! before every request that carries the key, not only at startup: the
//! engine can stop (or crash) and another program can take the port while
//! the app keeps running.

use std::fs::OpenOptions;
use std::path::PathBuf;
use std::process::{Child, ChildStdin, Command, Stdio};
use std::sync::Mutex;
use std::time::{Duration, Instant};

pub const DEFAULT_PORT: u16 = 8765;
const START_TIMEOUT: Duration = Duration::from_secs(120);

pub fn orca_home() -> PathBuf {
    if let Ok(h) = std::env::var("ORCA_HOME") {
        if !h.is_empty() {
            return PathBuf::from(h);
        }
    }
    dirs::home_dir().unwrap_or_else(|| PathBuf::from(".")).join(".orcarouter-lite")
}

pub fn port() -> u16 {
    std::env::var("ORCA_PORT").ok().and_then(|p| p.parse().ok()).unwrap_or(DEFAULT_PORT)
}

pub fn base_url(port: u16) -> String {
    format!("http://127.0.0.1:{port}")
}

fn healthy(port: u16) -> bool {
    ureq::get(&format!("{}/health", base_url(port)))
        .timeout(Duration::from_millis(800))
        .call()
        .is_ok()
}

/// The bundled engine next to the app's own executable, if there is one.
/// It is also the `orca` command-line tool.
pub fn sidecar() -> Option<PathBuf> {
    let exe = std::env::current_exe().ok()?;
    let name = if cfg!(windows) { "orca-engine.exe" } else { "orca-engine" };
    let p = exe.parent()?.join(name);
    p.exists().then_some(p)
}

fn engine_command() -> Command {
    #[allow(unused_mut)]
    let mut cmd = match sidecar() {
        Some(p) => Command::new(p),
        None => Command::new("orca"),
    };
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        const CREATE_NO_WINDOW: u32 = 0x0800_0000;
        cmd.creation_flags(CREATE_NO_WINDOW);
    }
    cmd
}

fn random_hex(bytes: usize) -> String {
    // Unpredictable enough for a challenge: hash the time, pid and an address.
    use sha2::{Digest, Sha256};
    let mut h = Sha256::new();
    h.update(format!("{:?}{}{:p}", Instant::now(), std::process::id(), &bytes).as_bytes());
    h.update(
        std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .unwrap_or_default()
            .as_nanos()
            .to_le_bytes(),
    );
    hex::encode(h.finalize())[..bytes * 2].to_string()
}

/// What the program on the port said when challenged for engine.json's secret.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Identity {
    /// It proved it holds the secret: our engine.
    Ours,
    /// No answer in time. Maybe busy or just woken from sleep, maybe hung:
    /// not proof of anything, so the key is withheld but nothing is torn down.
    NoAnswer,
    /// Nothing is listening on the port.
    Gone,
    /// Something answered without the proof (another program took the port),
    /// or there is no secret to check it against.
    NotOurs,
}

/// Ask whoever owns the port to prove it holds engine.json's secret.
pub fn check_identity(home: &std::path::Path, port: u16) -> Identity {
    let secret = std::fs::read_to_string(home.join("engine.json"))
        .ok()
        .and_then(|s| serde_json::from_str::<serde_json::Value>(&s).ok())
        .and_then(|v| v.get("secret").and_then(|s| s.as_str()).map(str::to_string))
        .unwrap_or_default();
    if secret.is_empty() {
        // Missing, or empty: anyone can compute an HMAC with an empty key.
        return Identity::NotOurs;
    }
    let challenge = random_hex(16);
    let resp = ureq::get(&format!("{}/health/identity", base_url(port)))
        .query("challenge", &challenge)
        .timeout(Duration::from_secs(3))
        .call();
    let proof = match resp {
        Ok(r) => r
            .into_json::<serde_json::Value>()
            .ok()
            .and_then(|v| v.get("proof").and_then(|p| p.as_str()).map(str::to_string))
            .unwrap_or_default(),
        Err(ureq::Error::Status(..)) => String::new(),
        Err(ureq::Error::Transport(t)) if t.kind() == ureq::ErrorKind::ConnectionFailed => return Identity::Gone,
        Err(_) => return Identity::NoAnswer,
    };
    if crate::logic::verify_proof(&secret, &challenge, &proof) {
        Identity::Ours
    } else {
        Identity::NotOurs
    }
}

/// `check_identity`, as the error the user sees when it isn't our engine.
pub fn verify_engine(home: &std::path::Path, port: u16) -> Result<(), String> {
    match check_identity(home, port) {
        Identity::Ours => Ok(()),
        Identity::NoAnswer => Err(format!(
            "The program on port {port} didn't answer in time, so Orca didn't use it. Try again in a moment."
        )),
        Identity::Gone => Err(format!("Nothing is answering on port {port}.")),
        Identity::NotOurs => Err(format!(
            "Another program is using port {port}, so Orca didn't start its engine there.              Quit that program, or set ORCA_PORT to a free port, and reopen Orca."
        )),
    }
}

pub struct Engine {
    pub port: u16,
    pub base_url: String,
    pub home: PathBuf,
    key: Mutex<String>,
    child: Mutex<Option<Child>>,
    stdin: Mutex<Option<ChildStdin>>,
}

impl Engine {
    /// Reuse an engine already listening on the port (e.g. `orca up` in a
    /// terminal) if it proves it is ours; otherwise start one.
    pub fn start() -> Result<Engine, String> {
        Self::start_at(orca_home(), port())
    }

    fn start_at(home: PathBuf, port: u16) -> Result<Engine, String> {
        std::fs::create_dir_all(&home).map_err(|e| format!("Can't create {}: {e}", home.display()))?;

        let mut child = None;
        let mut stdin = None;
        if healthy(port) {
            verify_engine(&home, port)?;
        } else {
            let log = OpenOptions::new()
                .create(true)
                .append(true)
                .open(home.join("engine.log"))
                .map_err(|e| e.to_string())?;
            let err = log.try_clone().map_err(|e| e.to_string())?;
            let log_path = home.join("engine.log");
            let log_start = std::fs::metadata(&log_path).map(|m| m.len()).unwrap_or(0);
            let mut spawned = engine_command()
                .args(["up", "--port", &port.to_string(), "--exit-with-stdin"])
                .env("ORCA_HOME", &home)
                .stdin(Stdio::piped())
                .stdout(Stdio::from(log))
                .stderr(Stdio::from(err))
                .spawn()
                .map_err(|e| format!("Couldn't start the Orca engine: {e}"))?;
            stdin = spawned.stdin.take();
            let deadline = Instant::now() + START_TIMEOUT;
            loop {
                if healthy(port) {
                    break;
                }
                if let Ok(Some(_status)) = spawned.try_wait() {
                    // The engine explains itself on its last line (a locked
                    // keychain, a port in use); show that, not just the log path.
                    let written = std::fs::read(&log_path).unwrap_or_default();
                    let start = (log_start as usize).min(written.len());
                    let new_output = String::from_utf8_lossy(&written[start..]);
                    return Err(crate::logic::startup_failure(&new_output, &log_path.display().to_string()));
                }
                if Instant::now() > deadline {
                    let _ = spawned.kill();
                    let _ = spawned.wait();
                    return Err(format!(
                        "The Orca engine didn't start within {} seconds. See {}",
                        START_TIMEOUT.as_secs(),
                        home.join("engine.log").display()
                    ));
                }
                std::thread::sleep(Duration::from_millis(250));
            }
            verify_engine(&home, port)?;
            child = Some(spawned);
        }

        let key = Self::read_key(&home)?;
        Ok(Engine {
            port,
            base_url: base_url(port),
            home,
            key: Mutex::new(key),
            child: Mutex::new(child),
            stdin: Mutex::new(stdin),
        })
    }

    fn read_key(home: &std::path::Path) -> Result<String, String> {
        // The engine writes its app key during startup; give it a moment.
        let key_path = home.join("app.key");
        let deadline = Instant::now() + Duration::from_secs(15);
        loop {
            if let Ok(k) = std::fs::read_to_string(&key_path) {
                let k = k.trim().to_string();
                if !k.is_empty() {
                    return Ok(k);
                }
            }
            if Instant::now() > deadline {
                return Err(format!("The engine is running but {} is missing.", key_path.display()));
            }
            std::thread::sleep(Duration::from_millis(200));
        }
    }

    pub fn key(&self) -> String {
        self.key.lock().map(|k| k.clone()).unwrap_or_default()
    }

    /// What the program on the port says when challenged.
    pub fn identity(&self) -> Identity {
        check_identity(&self.home, self.port)
    }

    /// Does the program on the port still prove it is our engine? The key is
    /// only ever sent when it does.
    pub fn verified(&self) -> bool {
        self.identity() == Identity::Ours
    }

    /// The engine as the poll sees it: `Gone` when one we started exited,
    /// nothing listens on the port any more, or whatever is there (another
    /// program that took the port) can't prove it is ours. Answering `/health`
    /// is not enough, since any program can. An engine that is merely slow to
    /// answer is `NoAnswer`, not gone.
    pub fn liveness(&self) -> Identity {
        let child_exited = match self.child.lock() {
            Ok(mut c) => c.as_mut().is_some_and(|child| matches!(child.try_wait(), Ok(Some(_)))),
            Err(_) => false,
        };
        match self.identity() {
            _ if child_exited => Identity::Gone,
            Identity::NotOurs => Identity::Gone,
            other => other,
        }
    }

    /// Is the engine definitely gone (see `liveness`)?
    pub fn exited(&self) -> bool {
        self.liveness() == Identity::Gone
    }

    pub fn summary(&self) -> Result<serde_json::Value, u16> {
        self.get_json(&format!("/v1/app/summary?tz_offset_minutes={}", crate::tz_offset_minutes()), 5)
    }

    /// The diagnostics report (`/v1/app/diagnostics`): versions, agents'
    /// and providers' states and the engine log's tail, with keys masked,
    /// paths under ~ and no prompt text. The engine builds it.
    pub fn diagnostics(&self) -> Result<String, u16> {
        let v = self.get_json("/v1/app/diagnostics", 20)?;
        v.get("text").and_then(|t| t.as_str()).map(str::to_string).ok_or(0)
    }

    /// `orca diagnostics` from the bundled engine, for when the engine isn't
    /// answering: the CLI builds the same report without the HTTP part.
    pub fn cli_diagnostics() -> Option<String> {
        let mut child = engine_command()
            .arg("diagnostics")
            .env("ORCA_HOME", orca_home())
            .stdin(Stdio::null())
            .stdout(Stdio::piped())
            .stderr(Stdio::null())
            .spawn()
            .ok()?;
        let mut out = child.stdout.take()?;
        let reader = std::thread::spawn(move || {
            let mut text = String::new();
            std::io::Read::read_to_string(&mut out, &mut text).ok().map(|_| text)
        });
        let deadline = Instant::now() + Duration::from_secs(30);
        loop {
            match child.try_wait() {
                Ok(Some(status)) => {
                    let text = reader.join().ok().flatten()?;
                    return (status.success() && !text.trim().is_empty()).then_some(text);
                }
                Ok(None) if Instant::now() < deadline => std::thread::sleep(Duration::from_millis(100)),
                _ => {
                    let _ = child.kill();
                    let _ = child.wait();
                    return None;
                }
            }
        }
    }

    /// GET an app endpoint with the app key, picking up a re-minted key once.
    /// The key is only sent after the program on the port proves it is our
    /// engine; otherwise this fails like an unreachable engine (0).
    fn get_json(&self, path: &str, timeout_secs: u64) -> Result<serde_json::Value, u16> {
        let call = |key: &str| -> Result<serde_json::Value, u16> {
            if !self.verified() {
                return Err(0);
            }
            match ureq::get(&format!("{}{}", self.base_url, path))
                .set("Authorization", &format!("Bearer {key}"))
                .timeout(Duration::from_secs(timeout_secs))
                .call()
            {
                Ok(r) => r.into_json().map_err(|_| 0),
                Err(ureq::Error::Status(code, _)) => Err(code),
                Err(_) => Err(0),
            }
        };
        match call(&self.key()) {
            Err(401) | Err(403) => {
                // app.key may have been re-minted; pick up the new one.
                let fresh = Self::read_key(&self.home).map_err(|_| 401u16)?;
                if let Ok(mut k) = self.key.lock() {
                    *k = fresh.clone();
                }
                call(&fresh).map_err(|code| if code == 0 { 0 } else { 401 })
            }
            other => other,
        }
    }

    /// The desktop settings (`/v1/app/settings`): budget, mode, start at login.
    pub fn settings(&self) -> Result<serde_json::Value, u16> {
        self.get_json("/v1/app/settings", 5)
    }

    /// Close the engine's stdin (it exits on EOF), then make sure it's gone.
    pub fn stop(&self) {
        if let Ok(mut s) = self.stdin.lock() {
            s.take();
        }
        if let Some(mut child) = self.child.lock().ok().and_then(|mut c| c.take()) {
            let deadline = Instant::now() + Duration::from_secs(5);
            while Instant::now() < deadline {
                if let Ok(Some(_)) = child.try_wait() {
                    return;
                }
                std::thread::sleep(Duration::from_millis(100));
            }
            let _ = child.kill();
            let _ = child.wait();
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::io::{Read, Write};
    use std::net::TcpListener;
    use std::sync::atomic::{AtomicUsize, Ordering};
    use std::sync::Arc;

    const SECRET: &str = "launch-secret";

    /// A program on a loopback port that answers `/health` like an engine.
    /// `honest` holds engine.json's secret and proves it; otherwise it sends
    /// a made-up proof. Counts requests that carried an Authorization header.
    fn listener(honest: bool, identity_key: &'static str) -> (u16, Arc<AtomicUsize>) {
        let l = TcpListener::bind("127.0.0.1:0").unwrap();
        let port = l.local_addr().unwrap().port();
        let auth = Arc::new(AtomicUsize::new(0));
        let seen = auth.clone();
        std::thread::spawn(move || {
            for stream in l.incoming() {
                let Ok(mut s) = stream else { continue };
                let mut buf = [0u8; 8192];
                let n = s.read(&mut buf).unwrap_or(0);
                let req = String::from_utf8_lossy(&buf[..n]).to_string();
                if req.to_ascii_lowercase().contains("\nauthorization:") {
                    seen.fetch_add(1, Ordering::SeqCst);
                }
                let target = req.split_whitespace().nth(1).unwrap_or("/").to_string();
                let body = if let Some(q) = target.strip_prefix("/health/identity?challenge=") {
                    let proof = if honest {
                        use hmac::{Hmac, Mac};
                        let mut mac = Hmac::<sha2::Sha256>::new_from_slice(identity_key.as_bytes()).unwrap();
                        mac.update(q.as_bytes());
                        hex::encode(mac.finalize().into_bytes())
                    } else {
                        "00".repeat(32)
                    };
                    format!("{{\"proof\":\"{proof}\"}}")
                } else {
                    "{\"text\":\"ok\"}".to_string()
                };
                let _ = write!(
                    s,
                    "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}",
                    body.len(),
                    body
                );
            }
        });
        (port, auth)
    }

    fn home(secret: &str) -> PathBuf {
        let dir = std::env::temp_dir().join(format!("orca-engine-test-{}", random_hex(8)));
        std::fs::create_dir_all(&dir).unwrap();
        std::fs::write(dir.join("engine.json"), format!("{{\"secret\":\"{secret}\"}}")).unwrap();
        std::fs::write(dir.join("app.key"), "app-key-123").unwrap();
        dir
    }

    /// An engine the app already trusts (as after a successful start), whose
    /// port now belongs to `port`'s listener.
    fn engine_on(port: u16, home: PathBuf) -> Engine {
        Engine {
            port,
            base_url: base_url(port),
            home,
            key: Mutex::new("app-key-123".into()),
            child: Mutex::new(None),
            stdin: Mutex::new(None),
        }
    }

    #[test]
    fn an_impostor_on_the_port_never_gets_the_key() {
        let (port, auth) = listener(false, SECRET);
        let eng = engine_on(port, home(SECRET));
        assert!(eng.summary().is_err());
        assert!(eng.settings().is_err());
        assert!(eng.diagnostics().is_err());
        assert!(!eng.verified());
        // A reused `orca up` that stopped: the port still answers /health,
        // but the engine is gone.
        assert!(eng.exited());
        assert_eq!(auth.load(Ordering::SeqCst), 0);
    }

    #[test]
    fn restarting_against_an_impostor_fails_without_sending_the_key() {
        let (port, auth) = listener(false, SECRET);
        let err = Engine::start_at(home(SECRET), port).err().expect("must refuse the impostor");
        assert!(err.contains("Another program is using port"), "{err}");
        assert_eq!(auth.load(Ordering::SeqCst), 0);
    }

    #[test]
    fn our_engine_gets_the_key() {
        let (port, auth) = listener(true, SECRET);
        let eng = engine_on(port, home(SECRET));
        assert!(eng.verified());
        assert!(!eng.exited());
        assert!(eng.summary().is_ok());
        assert!(eng.settings().is_ok());
        assert_eq!(auth.load(Ordering::SeqCst), 2);
    }

    #[test]
    fn a_slow_engine_is_not_taken_for_gone_but_gets_no_key() {
        // Accepts connections and reads the request, but answers too late.
        let l = TcpListener::bind("127.0.0.1:0").unwrap();
        let port = l.local_addr().unwrap().port();
        let auth = Arc::new(AtomicUsize::new(0));
        let seen = auth.clone();
        std::thread::spawn(move || {
            for stream in l.incoming() {
                let Ok(mut s) = stream else { continue };
                let seen = seen.clone();
                std::thread::spawn(move || {
                    let mut buf = [0u8; 8192];
                    let n = s.read(&mut buf).unwrap_or(0);
                    if String::from_utf8_lossy(&buf[..n]).to_ascii_lowercase().contains("
authorization:") {
                        seen.fetch_add(1, Ordering::SeqCst);
                    }
                    std::thread::sleep(Duration::from_secs(5));
                });
            }
        });
        let eng = engine_on(port, home(SECRET));
        assert_eq!(eng.identity(), Identity::NoAnswer);
        assert!(!eng.verified());
        assert!(!eng.exited(), "a late answer must not count as a dead engine");
        assert!(eng.summary().is_err());
        assert_eq!(auth.load(Ordering::SeqCst), 0);
    }

    #[test]
    fn nothing_listening_is_gone() {
        let port = TcpListener::bind("127.0.0.1:0").unwrap().local_addr().unwrap().port();
        let eng = engine_on(port, home(SECRET));
        assert_eq!(eng.identity(), Identity::Gone);
        assert!(eng.exited());
    }

    #[test]
    fn an_impostor_is_not_ours_and_counts_as_gone() {
        let (port, _) = listener(false, SECRET);
        let eng = engine_on(port, home(SECRET));
        assert_eq!(eng.identity(), Identity::NotOurs);
        assert_eq!(eng.liveness(), Identity::Gone);
    }

    #[test]
    fn an_empty_secret_proves_nothing() {
        // Anyone can compute an HMAC keyed with "".
        let (port, auth) = listener(true, "");
        let eng = engine_on(port, home(""));
        assert!(!eng.verified());
        assert!(eng.summary().is_err());
        assert_eq!(auth.load(Ordering::SeqCst), 0);
    }
}
