use std::{
    collections::BTreeMap,
    path::{Path, PathBuf},
};

use super::{
    GeneratedFile, HpnDirection, HpnSshForward, HpnSshServer, ListenerClaim, ProcessSpec,
    TunnelListenerScheme, TunnelSpec, WstunnelReverse, WstunnelServer,
};

pub(super) struct TunnelCompilation {
    pub(super) processes: Vec<ProcessSpec>,
    pub(super) generated_files: Vec<GeneratedFile>,
    pub(super) listeners: Vec<ListenerClaim>,
}

pub(super) fn compile_tunnels(
    config: &super::Config,
    state_dir: &Path,
    artifact_paths: &std::collections::HashMap<String, PathBuf>,
    check_only: bool,
) -> Result<TunnelCompilation, String> {
    let mut compilation = TunnelCompilation {
        processes: config.processes.clone(),
        generated_files: Vec::new(),
        listeners: Vec::new(),
    };
    for tunnel in &config.tunnels {
        if !tunnel.enabled() {
            continue;
        }
        let binary = artifact_paths
            .get(tunnel.artifact())
            .ok_or_else(|| format!("tunnel {:?} references unavailable artifact", tunnel.id()))?;
        compile_tunnel(
            tunnel,
            binary,
            state_dir,
            config.bundle.as_ref().map(|bundle| bundle.root.as_path()),
            &mut compilation,
            check_only,
        )?;
    }
    Ok(compilation)
}

fn compile_tunnel(
    tunnel: &TunnelSpec,
    binary: &Path,
    state_dir: &Path,
    bundle_root: Option<&Path>,
    compilation: &mut TunnelCompilation,
    check_only: bool,
) -> Result<(), String> {
    match tunnel {
        TunnelSpec::ManagedReverse(spec) => {
            let bundle =
                bundle_root.ok_or_else(|| "managed lanes require a version 3 bundle".to_owned())?;
            let plan = spec.compile(binary, bundle, state_dir, check_only)?;
            compilation.processes.push(plan.process);
            compilation.generated_files.extend(plan.generated);
            compilation.listeners.extend(plan.listeners);
        }
        TunnelSpec::HpnSshForward(spec) => {
            compilation
                .processes
                .push(compile_hpn_forward(spec, binary)?);
            if spec.direction == HpnDirection::LocalSocks {
                compilation.listeners.push(ListenerClaim {
                    owner: spec.id.clone(),
                    bind: spec.listener.bind.clone(),
                    port: spec.listener.port,
                });
            }
        }
        TunnelSpec::HpnSshServer(spec) => {
            compilation.processes.push(compile_hpn_server(spec, binary));
        }
        TunnelSpec::WstunnelServer(spec) => {
            let process = compile_wstunnel_server(spec, binary, state_dir, compilation);
            compilation.processes.push(process);
            compilation.listeners.push(ListenerClaim {
                owner: spec.id.clone(),
                bind: spec.listener.bind.clone(),
                port: spec.listener.port,
            });
        }
        TunnelSpec::WstunnelReverse(spec) => {
            compilation
                .processes
                .push(compile_wstunnel_reverse(spec, binary)?);
        }
        TunnelSpec::RatholeService(spec) => {
            super::manifest_compile_rathole::compile_rathole(spec, binary, state_dir, compilation)?;
        }
    }
    Ok(())
}

fn compile_hpn_server(spec: &HpnSshServer, binary: &Path) -> ProcessSpec {
    ProcessSpec {
        id: spec.id.clone(),
        argv: vec![
            binary.display().to_string(),
            "-D".to_owned(),
            "-f".to_owned(),
            spec.config_file.display().to_string(),
        ],
        env: BTreeMap::new(),
        workdir: None,
        restart: spec.restart.clone(),
    }
}

fn compile_hpn_forward(spec: &HpnSshForward, binary: &Path) -> Result<ProcessSpec, String> {
    let mut argv = vec![
        binary.display().to_string(),
        "-N".to_owned(),
        "-o".to_owned(),
        "ExitOnForwardFailure=yes".to_owned(),
        "-o".to_owned(),
        "ServerAliveInterval=20".to_owned(),
        "-o".to_owned(),
        "ServerAliveCountMax=3".to_owned(),
        "-p".to_owned(),
        spec.peer.port.to_string(),
    ];
    append_host_key_options(&mut argv, spec)?;
    append_identity_options(&mut argv, spec);
    append_forward_option(&mut argv, spec)?;
    argv.push(format!("{}@{}", spec.peer.user, spec.peer.host));
    Ok(ProcessSpec {
        id: spec.id.clone(),
        argv,
        env: BTreeMap::new(),
        workdir: None,
        restart: spec.restart.clone(),
    })
}

fn append_host_key_options(argv: &mut Vec<String>, spec: &HpnSshForward) -> Result<(), String> {
    if spec.peer.strict_host_key {
        argv.extend(["-o".to_owned(), "StrictHostKeyChecking=yes".to_owned()]);
        argv.extend([
            "-o".to_owned(),
            format!(
                "UserKnownHostsFile={}",
                spec.peer
                    .known_hosts_file
                    .as_ref()
                    .ok_or_else(|| {
                        format!(
                            "tunnel {:?} hpnssh strict host checking requires known_hosts_file",
                            spec.id
                        )
                    })?
                    .display()
            ),
        ]);
    } else {
        argv.extend(["-o".to_owned(), "StrictHostKeyChecking=no".to_owned()]);
    }
    Ok(())
}

fn append_identity_options(argv: &mut Vec<String>, spec: &HpnSshForward) {
    if let Some(identity) = &spec.peer.identity_file {
        argv.extend(["-i".to_owned(), identity.display().to_string()]);
    }
    for option in &spec.peer.extra_options {
        argv.extend(["-o".to_owned(), option.clone()]);
    }
}

fn append_forward_option(argv: &mut Vec<String>, spec: &HpnSshForward) -> Result<(), String> {
    match spec.direction {
        HpnDirection::RemoteSocks => argv.extend([
            "-R".to_owned(),
            format!("{}:{}", spec.listener.bind, spec.listener.port),
        ]),
        HpnDirection::RemoteTcp => {
            let target = spec
                .listener
                .target
                .as_ref()
                .ok_or_else(|| format!("tunnel {:?} remote TCP target is missing", spec.id))?;
            argv.extend([
                "-R".to_owned(),
                format!(
                    "{}:{}:{}:{}",
                    spec.listener.bind, spec.listener.port, target.host, target.port
                ),
            ]);
        }
        HpnDirection::LocalSocks => argv.extend([
            "-D".to_owned(),
            format!("{}:{}", spec.listener.bind, spec.listener.port),
        ]),
    }
    Ok(())
}

fn compile_wstunnel_server(
    spec: &WstunnelServer,
    binary: &Path,
    state: &Path,
    compilation: &mut TunnelCompilation,
) -> ProcessSpec {
    let mut process = ProcessSpec {
        id: spec.id.clone(),
        argv: vec![
            binary.display().to_string(),
            "server".to_owned(),
            "--log-lvl".to_owned(),
            "WARN".to_owned(),
            "--nb-worker-threads".to_owned(),
            spec.worker_threads.to_string(),
            "--tls-certificate".to_owned(),
            spec.tls_certificate.display().to_string(),
            "--tls-private-key".to_owned(),
            spec.tls_private_key.display().to_string(),
        ],
        env: BTreeMap::new(),
        workdir: None,
        restart: spec.restart.clone(),
    };
    if let Some(port) = spec.fixed_reverse_port {
        let prefix = wstunnel_prefix(&spec.id, &spec.path_prefix);
        let path = state
            .join("generated")
            .join(format!("{}-wstunnel.yaml", spec.id));
        compilation.generated_files.push(GeneratedFile {
            path: path.clone(),
            content: format!(
                "restrictions:\n  - name: fixed-reverse\n    match:\n      - !PathPrefix \"^{prefix}$\"\n    allow:\n      - !ReverseTunnel\n        protocol: [Tcp, Udp]\n        port: [{port}]\n        cidr: [127.0.0.1/32]\n"
            ),
        });
        compilation.listeners.push(ListenerClaim {
            owner: spec.id.clone(),
            bind: "127.0.0.1".to_owned(),
            port,
        });
        process
            .argv
            .extend(["--restrict-config".to_owned(), path.display().to_string()]);
        process.env.insert(
            "TOKIO_WORKER_THREADS".to_owned(),
            spec.worker_threads.to_string(),
        );
    } else {
        process.argv.extend([
            "--restrict-http-upgrade-path-prefix".to_owned(),
            wstunnel_prefix(&spec.id, &spec.path_prefix),
        ]);
    }
    process.argv.push(format!(
        "wss://{}:{}",
        spec.listener.bind, spec.listener.port
    ));
    process
}

fn compile_wstunnel_reverse(spec: &WstunnelReverse, binary: &Path) -> Result<ProcessSpec, String> {
    let listener = render_wstunnel_listener(spec)?;
    let mut argv = vec![
        binary.display().to_string(),
        "client".to_owned(),
        "--log-lvl".to_owned(),
        "WARN".to_owned(),
        "--nb-worker-threads".to_owned(),
        spec.worker_threads.to_string(),
        "--tls-sni-override".to_owned(),
        spec.endpoint.tls_sni.clone(),
    ];
    if spec.endpoint.verify_certificate {
        argv.push("--tls-verify-certificate".to_owned());
    }
    argv.extend([
        "--http-upgrade-path-prefix".to_owned(),
        wstunnel_prefix(&spec.id, &spec.endpoint.path_prefix),
        "--reverse-tunnel-connection-retry-max-backoff".to_owned(),
        "15s".to_owned(),
        "--remote-to-local".to_owned(),
        listener,
    ]);
    let mut env = BTreeMap::new();
    if spec.forward_udp {
        argv.extend([
            "--remote-to-local".to_owned(),
            render_wstunnel_fixed(spec, "udp")?,
        ]);
        env.insert(
            "TOKIO_WORKER_THREADS".to_owned(),
            spec.worker_threads.to_string(),
        );
    }
    argv.push(spec.endpoint.url.clone());
    Ok(ProcessSpec {
        id: spec.id.clone(),
        argv,
        env,
        workdir: None,
        restart: spec.restart.clone(),
    })
}

fn wstunnel_prefix(id: &str, path: &str) -> String {
    if id.starts_with("owned-") {
        return path.trim_start_matches('/').to_owned();
    }
    path.to_owned()
}

fn render_wstunnel_listener(spec: &WstunnelReverse) -> Result<String, String> {
    match spec.remote_listener.scheme {
        TunnelListenerScheme::Socks5 => Ok(format!(
            "socks5://{}:{}",
            spec.remote_listener.bind, spec.remote_listener.port
        )),
        TunnelListenerScheme::Tcp => render_wstunnel_fixed(spec, "tcp"),
    }
}

fn render_wstunnel_fixed(spec: &WstunnelReverse, protocol: &str) -> Result<String, String> {
    let target = spec
        .remote_listener
        .target
        .as_ref()
        .ok_or_else(|| format!("tunnel {:?} fixed target is missing", spec.id))?;
    Ok(format!(
        "{protocol}://{}:{}:{}:{}",
        spec.remote_listener.bind, spec.remote_listener.port, target.host, target.port
    ))
}
