use std::{net::SocketAddr, path::Path};

use super::{
    GeneratedFile, ListenerClaim, ProcessSpec, RatholeRole, RatholeService, RatholeServiceMapping,
    RatholeTransportKind,
};

pub(super) fn compile_rathole(
    spec: &RatholeService,
    binary: &Path,
    state_dir: &Path,
    compilation: &mut super::manifest_compile_tunnels::TunnelCompilation,
) -> Result<(), String> {
    let path = state_dir
        .join("generated")
        .join(format!("{}.toml", spec.id));
    compilation.generated_files.push(GeneratedFile {
        path: path.clone(),
        content: render_rathole(spec)?,
    });
    compilation.processes.push(ProcessSpec {
        id: spec.id.clone(),
        argv: vec![
            binary.display().to_string(),
            format!("--{}", rathole_role_name(spec.role)),
            path.display().to_string(),
        ],
        env: Default::default(),
        workdir: None,
        restart: spec.restart.clone(),
    });
    if spec.role == RatholeRole::Server {
        add_rathole_server_listeners(spec, &mut compilation.listeners)?;
    }
    Ok(())
}

fn add_rathole_server_listeners(
    spec: &RatholeService,
    listeners: &mut Vec<ListenerClaim>,
) -> Result<(), String> {
    let control = spec.control.bind.as_ref().ok_or_else(|| {
        format!(
            "tunnel {:?} rathole server control bind is missing",
            spec.id
        )
    })?;
    listeners.push(listener_claim(&spec.id, control)?);
    for service in &spec.services {
        let bind = service
            .bind
            .as_ref()
            .ok_or_else(|| format!("tunnel {:?} rathole service bind is missing", service.id))?;
        listeners.push(listener_claim(&spec.id, bind)?);
    }
    Ok(())
}

fn render_rathole(spec: &RatholeService) -> Result<String, String> {
    let mut output = render_rathole_control(spec)?;
    render_rathole_transport(&mut output, spec);
    for service in &spec.services {
        render_rathole_service(&mut output, spec, service)?;
    }
    Ok(output)
}

fn render_rathole_control(spec: &RatholeService) -> Result<String, String> {
    match spec.role {
        RatholeRole::Server => {
            let bind =
                spec.control.bind.as_ref().ok_or_else(|| {
                    format!("tunnel {:?} rathole server bind is missing", spec.id)
                })?;
            Ok(format!("[server]\nbind_addr = {}\n", toml_string(bind)))
        }
        RatholeRole::Client => {
            let remote =
                spec.control.remote.as_ref().ok_or_else(|| {
                    format!("tunnel {:?} rathole client remote is missing", spec.id)
                })?;
            Ok(format!("[client]\nremote_addr = {}\n", toml_string(remote)))
        }
    }
}

fn render_rathole_transport(output: &mut String, spec: &RatholeService) {
    let Some(transport) = &spec.transport else {
        return;
    };
    // Rathole documents TCP knobs under client.transport.tcp. Server-side
    // transport tuning has a different surface and is intentionally rejected
    // until it has its own complete contract.
    output.push_str("\n[client.transport]\n");
    output.push_str(&format!(
        "type = {}\n",
        toml_string(rathole_transport_name(transport.kind))
    ));
    if transport.nodelay.is_some() || transport.keepalive_secs.is_some() {
        output.push_str("\n[client.transport.tcp]\n");
        if let Some(nodelay) = transport.nodelay {
            output.push_str(&format!("nodelay = {nodelay}\n"));
        }
        if let Some(keepalive_secs) = transport.keepalive_secs {
            output.push_str(&format!("keepalive_secs = {keepalive_secs}\n"));
        }
    }
}

fn render_rathole_service(
    output: &mut String,
    spec: &RatholeService,
    service: &RatholeServiceMapping,
) -> Result<(), String> {
    let (header, key, address) = match spec.role {
        RatholeRole::Server => (
            format!("\n[server.services.{}]\n", service.id),
            "bind_addr",
            service.bind.as_ref().ok_or_else(|| {
                format!("tunnel {:?} rathole service bind is missing", service.id)
            })?,
        ),
        RatholeRole::Client => (
            format!("\n[client.services.{}]\n", service.id),
            "local_addr",
            service.local.as_ref().ok_or_else(|| {
                format!("tunnel {:?} rathole service local is missing", service.id)
            })?,
        ),
    };
    output.push_str(&header);
    output.push_str(&format!("token = {}\n", toml_string(&service.token)));
    output.push_str(&format!("{key} = {}\n", toml_string(address)));
    Ok(())
}

fn toml_string(text: &str) -> String {
    format!(
        "\"{}\"",
        text.replace('\\', "\\\\")
            .replace('"', "\\\"")
            .replace('\n', "\\n")
    )
}

fn rathole_role_name(role: RatholeRole) -> &'static str {
    match role {
        RatholeRole::Server => "server",
        RatholeRole::Client => "client",
    }
}

fn rathole_transport_name(kind: RatholeTransportKind) -> &'static str {
    match kind {
        RatholeTransportKind::Tcp => "tcp",
        RatholeTransportKind::Tls => "tls",
        RatholeTransportKind::Noise => "noise",
    }
}

fn listener_claim(owner: &str, address: &str) -> Result<ListenerClaim, String> {
    let parsed: SocketAddr = address.parse().map_err(|_| {
        format!("tunnel {owner:?} address {address:?} must be an IP:port socket address")
    })?;
    Ok(ListenerClaim {
        owner: owner.to_owned(),
        bind: parsed.ip().to_string(),
        port: parsed.port(),
    })
}
