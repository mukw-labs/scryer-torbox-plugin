use base64::{Engine as _, engine::general_purpose::STANDARD};
use scryer_plugin_pdk::{
    HttpRequest, PluginDownloadClientCommand as Command,
    PluginDownloadClientCommandResult as Reply, config, http, plugin_error,
};
use scryer_plugin_sdk::{PluginDescriptor, PluginError, PluginErrorCode};
use serde_json::{Value, json};

wit_bindgen::generate!({
    world: "scryer:download-client/download-client@1.0.0",
    path: ["wit/host-v1.0.0", "wit/download-client-v1.0.0"],
    generate_all,
});

fn descriptor() -> PluginDescriptor {
    serde_json::from_str(include_str!("../descriptor.json")).expect("validated release descriptor")
}

fn invalid(message: &'static str) -> PluginError {
    plugin_error(PluginErrorCode::InvalidConfig, message).build()
}

fn setting(key: &str) -> Result<Option<String>, PluginError> {
    config::get(key).map_err(|_| invalid("Scryer could not read the client configuration."))
}

fn required(key: &str) -> Result<String, PluginError> {
    setting(key)?
        .filter(|s| !s.trim().is_empty())
        .ok_or_else(|| {
            invalid("Configure the companion address, instance name and both credentials.")
        })
}

fn forward(command: &Value) -> Result<Value, PluginError> {
    let base = required("base_url")?;
    let token = required("service_token")?;
    let key = required("api_key")?;
    let instance = required("instance")?;
    let descriptor = descriptor();
    let mut settings = serde_json::Map::new();
    for field in &descriptor
        .download_client()
        .expect("download client")
        .config_fields
    {
        if !matches!(
            field.key.as_str(),
            "host" | "port" | "use_ssl" | "service_token" | "api_key" | "instance"
        ) && let Some(value) = setting(&field.key)?.or_else(|| field.default_value.clone())
        {
            settings.insert(field.key.clone(), Value::String(value));
        }
    }
    let url = format!("{}/v1/command", base.trim_end_matches('/'));
    let credentials = STANDARD.encode(format!("{token}:{key}"));
    let request = HttpRequest::new(url)
        .with_method("POST")
        .with_header("Content-Type", "application/json")
        .with_header("Authorization", format!("Basic {credentials}"));
    let body = json!({"instance":instance,"settings":settings,"command":command});
    let response = http::request::<Vec<u8>>(&request, Some(body.to_string().into_bytes()))
        .map_err(|_| {
            plugin_error(
                PluginErrorCode::UpstreamUnavailable,
                "Companion unreachable. Check its address, TLS and network.",
            )
            .build()
        })?;
    match response.status_code() {
        200 => serde_json::from_slice(&response.body())
            .map_err(|_| invalid("Companion returned an unreadable response.")),
        401 | 403 => Err(invalid("Companion rejected its access token.")),
        _ => Err(plugin_error(
            PluginErrorCode::Temporary,
            "Companion failed the request. Check its health and version.",
        )
        .build()),
    }
}

fn dispatch(command: Command) -> Reply {
    let command = serde_json::to_value(command).expect("SDK command serializes");
    let operation = &command["operation"];
    let wrap = |result| json!({"operation":operation, "result":result});
    let result = forward(&command).unwrap_or_else(|err| json!({"err":err}));
    serde_json::from_value(wrap(result)).unwrap_or_else(|_| {
        serde_json::from_value(wrap(
            json!({"err":invalid("Companion returned an incompatible command result.")}),
        ))
        .expect("SDK error reply")
    })
}

scryer_plugin_pdk::scryer_download_client_component_main!(
    descriptor = descriptor,
    handler = dispatch
);

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn metadata_matches_build() {
        let d = descriptor();
        assert_eq!(d.version, env!("CARGO_PKG_VERSION"));
        assert_eq!(d.sdk_version, scryer_plugin_sdk::SDK_VERSION);
        assert_eq!(
            d.sdk_constraint,
            scryer_plugin_sdk::current_sdk_constraint()
        );
    }
}
