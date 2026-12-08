//! Entry point for `blumkin-agent`, spawned by `blumkin.agent.client`.

fn main() {
    server::run();
}

mod keychain;
mod paths;
mod peer;
mod presence;
mod presence_stats;
mod protocol;
mod secret_cache;
mod server;
mod version;
