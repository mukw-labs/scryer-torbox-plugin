use scryer_plugin_conformance::download_client::DownloadClientConformance;

#[test]
fn release_component() {
    DownloadClientConformance::new(env!("CARGO_MANIFEST_DIR"), "torbox").run();
}

#[test]
fn resolved_nzb_is_forwarded_as_an_add_command() {
    use scryer_plugin_conformance::download_client::{call_download_client, instantiate};
    use scryer_plugin_conformance::{ConfigSource, HttpScript, Script};
    use serde_json::{Value, json};
    use std::time::{SystemTime, UNIX_EPOCH};

    let nonce = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap()
        .as_nanos();
    let key = format!("fixture-key-{nonce}");
    let token = format!("fixture-token-{nonce}");
    let config = [
        ("base_url", "http://companion".into()),
        ("service_token", token.clone()),
        ("api_key", key.clone()),
        ("instance", "fixture".into()),
    ]
    .into_iter()
    .map(|(k, v)| (k.to_string(), v))
    .collect();
    let script = Script {
        config: ConfigSource::Resolved(config),
        http: HttpScript::status(200, br#"{"ok":{"client_item_id":"fixture-job"}}"#.to_vec()),
        ..Script::default()
    };
    let suite = DownloadClientConformance::new(env!("CARGO_MANIFEST_DIR"), "torbox");
    let (mut store, plugin) = instantiate(&suite.wasm_path(), script);
    let cmd = json!({"operation":"add","request":{"source":{"kind":"nzb","nzb_bytes_base64":"PG56Yi8+"},"release":{},"title":{"title_name":"Fixture","media_facet":"series"},"routing":{}}});
    let reply = call_download_client(
        &mut store,
        &plugin,
        serde_json::from_value(cmd.clone()).unwrap(),
    );
    assert_eq!(
        serde_json::to_value(reply).unwrap()["result"]["ok"]["client_item_id"],
        "fixture-job"
    );
    let req = store
        .data()
        .script
        .request_to("http://companion/v1/command")
        .unwrap();
    use base64::{Engine as _, engine::general_purpose::STANDARD};
    let header = req
        .header("Authorization")
        .unwrap()
        .strip_prefix("Basic ")
        .unwrap();
    assert_eq!(
        STANDARD.decode(header).unwrap(),
        format!("{token}:{key}").as_bytes()
    );
    let body: Value = serde_json::from_slice(&req.body).unwrap();
    assert_eq!(body["command"], cmd);
    assert!(!body.to_string().contains(&key) && !body.to_string().contains(&token));
}
