import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from deploy.omni.workstation_edge import render_config
from tuber_studio.app import create_app
from tuber_studio.core.authority import BusinessAuthorityError, acquire_business_writer
from tuber_studio.core.config import RETIRED_SECTIONS, Settings


def test_workstation_edge_renders_https_only_with_original_request_origin_and_scoped_socket_routes():
    config = render_config("/studio-test", "http://omni-gateway:8000/", "18443")
    assert "listen 8443 ssl;" in config and config.count("listen ") == 1
    assert "include /etc/nginx/mime.types;" in config
    assert "location ~ ^/studio-test(?:/|$)" in config
    assert 'set $gateway "http://omni-gateway:8000";' in config
    assert "proxy_set_header Host $http_host;" in config
    assert "proxy_set_header X-Forwarded-Proto https;" in config
    assert "proxy_buffering off;" in config
    assert "/v1/(?:realtime|avatar/sessions/[A-Za-z0-9_-]+/events)" in config
    assert "proxy_pass $gateway$studio_gateway_path$is_args$args;" in config
    assert 'proxy_set_header Cookie "";' in config and 'proxy_set_header Authorization "";' in config
    assert "${STUDIO_" not in config


@pytest.mark.parametrize(("prefix", "gateway", "port"), [
    ("/nested/path", "http://omni-gateway:8000", "18443"),
    ("/studio", 'http://omni-gateway:8000"; include /tmp/another.conf;', "18443"),
    ("/studio", "http://omni-gateway:8000", "80"),
    ("/studio", "http://omni-gateway:8000", "443"),
    ("/studio", "http://omni-gateway:8000", "65536"),
])
def test_workstation_edge_rejects_invalid_port_or_nginx_template_values(prefix, gateway, port):
    with pytest.raises(ValueError):
        render_config(prefix, gateway, port)


def test_first_authoritative_start_rewrites_the_old_connection(tmp_path):
    path = tmp_path / "studio.json"
    old = {"tts": {"voice_id": "yaoyao_sovits_v2"}}
    path.write_text(json.dumps(old))
    settings = Settings(runtime=tmp_path)
    with acquire_business_writer(tmp_path), pytest.raises(BusinessAuthorityError):
        create_app(settings)
    assert json.loads(path.read_text()) == old
    with TestClient(create_app(settings)):
        assert json.loads(path.read_text()) == settings.data
        assert settings.data["voice_id"] == "yaoyao_reference"
        assert not settings.data.keys() & RETIRED_SECTIONS


def test_new_configuration_has_one_connection_and_two_protocols(tmp_path):
    settings = Settings(runtime=tmp_path)
    omni = settings.data["omni"]
    assert not settings.data.keys() & RETIRED_SECTIONS
    assert settings.responses_config["base_url"] == omni["base_url"].removesuffix("/v1") + "/llm/v1"
    assert settings.video_config["base_url"] == settings.responses_config["base_url"]
    assert settings.video_config["model"] == settings.responses_config["model"]
    assert settings.video_config["enable_thinking"]
    assert settings.data["voice_id"] == "whale_reference"
    assert not (tmp_path / "inference-token").exists()


def test_old_remote_voice_name_cannot_be_interpreted_as_a_reference_profile(tmp_path):
    config = tmp_path / "studio.json"
    config.write_text(json.dumps({"tts": {"kind": "openai_compatible", "voice": "yaoyao_sovits_v2"}}))
    settings = Settings(runtime=tmp_path)
    assert settings.data["voice_id"] == "external_api"


@pytest.mark.parametrize("old_voice,current", [
    ("whale_sovits_v2", "whale_reference"), ("yaoyao_sovits_v2", "yaoyao_reference"),
    ("whale_sample_v1", "whale_sample_v1"), ("external_api", "external_api"),
])
def test_existing_gateway_profile_migrates_in_memory_and_persists_on_save(tmp_path, old_voice, current):
    root = "https://studio.example/proxy"
    settings = Settings(runtime=tmp_path)
    legacy = {k: v for k, v in settings.data.items() if k not in {"omni", "voice_id"}}
    legacy.update(llm={"base_url": root + "/v1", "kind": "openai_compatible", "model": "my-omni",
                       "enable_thinking": False, "operations_max_tokens": 3011},
                  tts={"kind": "gpt_sovits", "base_url": "https://retired.example", "voice_id": old_voice},
                  video_vision={"adapter": "omni", "model": "my-omni", "base_url": root + "/v1", "model_revision": "pin"},
                  responses={"base_url": root + "/llm/v1", "model": "worker", "parallel_reads": 3},
                  inference_broker={"enabled": True}, work_mode_profiles={"live": {}}, operator_extension="original")
    settings.path.write_text(json.dumps(legacy), encoding="utf-8")
    settings.credentials_path.write_text(json.dumps({
        "llm": {"base_url": root + "/v1", "key": "front-key"},
        "tts": {"base_url": "https://retired.example", "key": "old-key"},
    }), encoding="utf-8")
    loaded = Settings(runtime=tmp_path)
    assert loaded.data["voice_id"] == loaded.voice(old_voice)["id"] == current
    assert loaded.data["operator_extension"] == "original"
    assert loaded.data["omni"]["operations_max_tokens"] == 3011
    assert loaded.video_config["base_url"] == root + "/llm/v1"
    assert loaded.video_config["model"] == "worker"
    # The old pin described the foreground checkpoint, not the background model.
    assert loaded.video_config["model_revision"] == "" and loaded.video_config["enable_thinking"]
    assert not loaded.data["omni"]["enable_thinking"]
    assert (loaded.responses_config["model"], loaded.responses_config["parallel_reads"]) == ("worker", 3)
    assert loaded.provider_keys == {"omni": "front-key"}
    assert "old-key" not in str(loaded.public_data())
    assert json.loads(loaded.path.read_text()) == legacy
    # An unrelated public settings save must migrate the scoped key as well.
    loaded.save_public(loaded.data)
    again = Settings(runtime=tmp_path)
    assert again.data == loaded.data and again.provider_key("omni") == "front-key"
    assert not again.data.keys() & RETIRED_SECTIONS
    assert set(json.loads(again.credentials_path.read_text())) == {"omni"}


def test_video_checkpoint_pin_is_specific_to_background_model(tmp_path):
    settings = Settings(runtime=tmp_path)
    current = settings.data["omni"] | {
        "video_options": {"model_revision": "old-front-pin", "background_model_revision": "background-pin"},
    }
    settings.path.write_text(json.dumps(settings.data | {"omni": current}), encoding="utf-8")
    loaded = Settings(runtime=tmp_path)
    assert loaded.video_config["model_revision"] == "background-pin"
    assert "model_revision" not in loaded.data["omni"]["video_options"]


def test_workstation_social_overlay_only_relays_qq_callbacks_and_mounts_private_ipc():
    root = Path(__file__).resolve().parents[2] / "deploy/omni"
    overlay = (root / "workstation-social.compose.yml").read_text(encoding="utf8")
    ingress = (root / "qq-callback.conf").read_text(encoding="utf8")
    path = "/api/v1/operations/social/callbacks/qq"
    assert "wechaty-ipc:/run/wechaty:ro" in overlay
    assert "127.0.0.1:${TUBER_QQ_CALLBACK_PORT:-17852}:8444" in overlay
    assert "include /etc/studio/callbacks/*.conf;" in render_config("/studio", "http://localhost:8000", "18443")
    assert f"location = {path} " in ingress and ingress.count("proxy_pass ") == 1
    assert f"proxy_pass http://127.0.0.1:9020{path};" in ingress
    assert "proxy_pass_request_headers off;" in ingress and "location / { return 404; }" in ingress
    assert "proxy_next_upstream off;" in ingress and "$request_method != POST" in ingress
    for header in ("X-Bot-Appid", "X-Signature-Timestamp", "X-Signature-Ed25519"):
        assert f"proxy_set_header {header} " in ingress
