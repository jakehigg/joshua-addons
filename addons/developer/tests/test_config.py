"""developer.yaml and the environment. A bad setting stops the start and names the key."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml
from conftest import CONFIG
from joshua_developer import config as config_module
from joshua_developer.config import (
    ConfigError,
    builtin_personas,
    load_config,
    parse_config,
    parse_tokens,
    settings_from_env,
)

ADDON_DIR = Path(__file__).resolve().parents[1]
# The base image of a run: the image the addon ships with its validators.
BASE_IMAGE = "ghcr.io/jakehigg/joshua-addons-developer-worker"


def write_config(tmp_path: Path, data: object) -> Path:
    path = tmp_path / "developer.yaml"
    path.write_text(yaml.safe_dump(data) if not isinstance(data, str) else data)
    return path


def env_for(path: Path, **extra: str) -> dict[str, str]:
    return {"DEVELOPER_CONFIG": str(path), **extra}


def test_defaults_without_a_file(tmp_path: Path) -> None:
    settings = settings_from_env({"DEVELOPER_CONFIG": str(tmp_path / "missing.yaml")})
    assert settings.data_dir == Path("/data")
    assert settings.db_path == Path("/data/developer.db")
    assert settings.open is True
    assert settings.will_notify is False
    assert settings.worker_runtime == "stub"
    config = settings.config
    assert config.network == "off"
    assert config.default_persona == "opus"
    assert config.max_workers == 2
    assert set(config.personas) == {"sonnet", "opus", "fable"}
    assert config.personas["opus"].timeout_s == 2400
    assert config.people == {}
    assert config.ask_wait_s == 7200
    assert config.ask_wait_of("opus") == 7200
    assert config.work.keep_failed == 7
    assert config.work.max_resumes == 2


def test_the_run_settings(tmp_path: Path) -> None:
    missing = {"DEVELOPER_CONFIG": str(tmp_path / "missing.yaml")}
    unset = settings_from_env(missing)
    assert unset.tasks_url is None and unset.core_url is None and unset.gateway_url is None
    assert unset.config.runs.ceiling_five_hour_pct == 80
    assert unset.config.runs.ceiling_seven_day_pct == 90
    assert unset.config.runs.resume_five_hour_pct == 40
    assert unset.config.runs.resume_seven_day_pct == 45
    path = write_config(
        tmp_path,
        {**CONFIG, "runs": {"ceiling_five_hour_pct": 70, "resume_five_hour_pct": 30}},
    )
    settings = settings_from_env(
        env_for(
            path,
            TASKS_URL="http://tasks:8000",
            CORE_URL="http://joshua-core:8000",
            GATEWAY_URL="http://joshua-gateway:8000",
        )
    )
    assert settings.tasks_url == "http://tasks:8000"
    assert settings.core_url == "http://joshua-core:8000"
    assert settings.gateway_url == "http://joshua-gateway:8000"
    assert settings.config.runs.ceiling_five_hour_pct == 70
    assert settings.config.runs.ceiling_seven_day_pct == 90
    assert settings.config.runs.resume_five_hour_pct == 30
    assert settings.config.runs.resume_seven_day_pct == 45


def test_the_plan_example_loads(tmp_path: Path) -> None:
    path = write_config(tmp_path, CONFIG)
    settings = settings_from_env(
        env_for(
            path,
            DEVELOPER_TOKENS="alex=t1, mia=t2",
            ADDON_TOKEN="t0",
            DEVELOPER_DATA_DIR="/srv/dev",
            CHANNELS_URL="http://channels:8000",
            JOSHUA_TOKEN_DEVELOPER="fleet",
            WORKER_IMAGE="example/worker:1",
        )
    )
    assert settings.data_dir == Path("/srv/dev")
    assert {c.person for c in settings.tokens.values()} == {"alex", "mia", None}
    assert settings.will_notify is True
    assert settings.worker_image == "example/worker:1"
    alex = settings.config.people["alex"]
    assert alex.git is not None and alex.git.name == "Alex Example"
    assert alex.platforms["github.com"].token_env == "GITHUB_TOKEN_ALEX"
    assert settings.config.platforms["gitlab.example.net"].kind == "gitlab"


def test_a_bare_yaml_off_and_on_mean_the_network_setting(tmp_path: Path) -> None:
    assert load_config(write_config(tmp_path, "network: off\n")).network == "off"
    assert load_config(write_config(tmp_path, "network: on\n")).network == "on"


def test_personas_in_the_file_merge_over_the_builtins() -> None:
    config = parse_config(
        {
            "default_persona": "quick",
            "personas": {
                "quick": {"model": "claude-haiku-5", "max_turns": 5, "timeout_s": 60},
                "opus": {"model": "claude-opus-5", "max_turns": 10, "timeout_s": 600},
            },
        }
    )
    assert set(config.personas) == {"quick", "sonnet", "opus", "fable"}
    assert config.personas["quick"].effort == "high"
    assert config.personas["opus"].max_turns == 10
    assert config.personas["opus"].timeout_s == 600
    assert config.personas["sonnet"] == builtin_personas()["sonnet"]
    assert set(builtin_personas()) == {"sonnet", "opus", "fable"}


def test_the_ask_wait_of_a_persona_wins_over_the_instance_value() -> None:
    config = parse_config(
        {
            "ask_wait_s": 1800,
            "personas": {
                "quick": {"model": "m", "max_turns": 5, "timeout_s": 60, "ask_wait_s": 300},
            },
        }
    )
    assert config.ask_wait_of("quick") == 300
    assert config.ask_wait_of("opus") == 1800
    # A persona that is gone takes the default persona.
    assert config.ask_wait_of("retired") == 1800
    assert config.persona_of("retired") == config.personas["opus"]


def test_worker_limits_have_defaults_and_refuse_a_bad_value() -> None:
    config = parse_config({})
    assert config.worker.memory == "2g"
    assert config.worker.cpus == 2.0
    custom = parse_config({"worker": {"memory": "512m", "cpus": 0.5}})
    assert custom.worker.memory == "512m"
    assert config.worker.disk == "4Gi"
    assert config.worker.disk_docker_storage_opt is False
    disk = parse_config({"worker": {"disk": "20Gi", "disk_docker_storage_opt": True}})
    assert disk.worker.disk == "20Gi" and disk.worker.disk_docker_storage_opt is True
    for bad in (
        {"memory": "lots"},
        {"cpus": 0},
        {"swap": "1g"},
        {"disk": "4g"},
        {"disk": "0Gi"},
        {"disk": "lots"},
    ):
        with pytest.raises(ConfigError) as exc:
            parse_config({"worker": bad})
        assert "worker" in str(exc.value)


def test_the_packages_block_is_off_by_default_and_takes_host_names() -> None:
    config = parse_config({})
    assert config.packages.enabled is False
    assert config.packages.hosts == []
    on = parse_config(
        {"packages": {"enabled": True, "hosts": ["registry.npmjs.org", "files.pythonhosted.org"]}}
    )
    assert on.packages.enabled is True
    assert on.packages.hosts == ["registry.npmjs.org", "files.pythonhosted.org"]


@pytest.mark.parametrize(
    "host",
    [
        "*.npmjs.org",
        "https://registry.npmjs.org",
        "registry.npmjs.org/path",
        "registry.npmjs.org:443",
        "Registry.NpmJS.org",
        "203.0.113.7",
        "",
    ],
)
def test_a_package_host_that_is_not_a_name_is_refused(host: str) -> None:
    with pytest.raises(ConfigError) as exc:
        parse_config({"packages": {"enabled": True, "hosts": [host]}})
    assert "packages.hosts[0]" in str(exc.value)


@pytest.mark.parametrize(
    ("data", "key"),
    [
        ({"default_persona": "haiku"}, "default_persona"),
        ({"packages": {"enabled": "maybe"}}, "packages.enabled"),
        ({"packages": {"hosts": "registry.npmjs.org"}}, "packages.hosts"),
        ({"packages": {"allow": ["registry.npmjs.org"]}}, "packages.allow"),
        ({"people": {"alex": {"default_persona": "haiku"}}}, "people.alex.default_persona"),
        ({"network": "maybe"}, "network"),
        ({"max_workers": 0}, "max_workers"),
        ({"work": {"max_resumes": -1}}, "work.max_resumes"),
        ({"work": {"max_resumes": "2"}}, "work.max_resumes"),
        ({"ask_wait_s": 0}, "ask_wait_s"),
        ({"ask_wait_s": "60"}, "ask_wait_s"),
        ({"ask_wait_s": 1.5}, "ask_wait_s"),
        ({"ask_wait_s": True}, "ask_wait_s"),
        (
            {"personas": {"q": {"model": "m", "max_turns": 1, "timeout_s": 1, "ask_wait_s": -5}}},
            "personas.q.ask_wait_s",
        ),
        ({"platforms": {"github.com": {"kind": "svn", "token_env": "X"}}}, "platforms.github.com"),
        ({"platforms": {"github.com": {"kind": "github", "token_env": "lower"}}}, "token_env"),
        ({"platforms": {"GitHub.com": {"kind": "github", "token_env": "X"}}}, "platforms.GitHub"),
        ({"people": {"alex": {"platforms": {"git.example.org": {"token_env": "X"}}}}}, "kind"),
        ({"people": {"Alex": {}}}, "people.Alex"),
        ({"personas": {"Big One": {"model": "m", "max_turns": 1, "timeout_s": 1}}}, "Big One"),
        ({"surprise": 1}, "surprise"),
        ({"people": {"alex": {"git": {"name": "A", "email": "not-an-email"}}}}, "email"),
    ],
)
def test_a_bad_value_names_its_key(data: dict, key: str) -> None:
    with pytest.raises(ConfigError) as exc:
        parse_config(data)
    assert key in str(exc.value)
    assert str(exc.value).startswith("developer.yaml:")


@pytest.mark.parametrize(
    "token",
    [
        "sk-ant-oat01-SECRETSECRET",
        "glpat-SECRETSECRET",
        "ghp_SECRETSECRET",
        "github_pat_SECRETSECRET",
        "xoxb-SECRETSECRET",
        "AKIASECRETSECRET1234",
    ],
)
def test_a_literal_token_is_refused_and_never_repeated(tmp_path: Path, token: str) -> None:
    data = {
        "platforms": {"github.com": {"kind": "github", "token_env": token}},
    }
    with pytest.raises(ConfigError) as exc:
        load_config(write_config(tmp_path, data))
    message = str(exc.value)
    assert "platforms.github.com.token_env" in message
    assert "SECRETSECRET" not in message
    assert token not in message


def test_a_literal_token_in_a_list_or_a_key_is_refused() -> None:
    with pytest.raises(ConfigError) as exc:
        parse_config({"repos": ["github.com/x/*", "ghp_SECRET"]})
    assert "repos[1]" in str(exc.value)
    assert "ghp_SECRET" not in str(exc.value)
    with pytest.raises(ConfigError) as exc:
        parse_config({"people": {"ghp_SECRET": {}}})
    assert "people" in str(exc.value)
    assert "ghp_SECRET" not in str(exc.value)


def test_a_word_that_starts_with_akia_is_not_a_token() -> None:
    config = parse_config(
        {"people": {"akia": {}}, "repos": ["github.com/x/AKIA_ROLE", "github.com/x/AKIAshort"]}
    )
    assert "akia" in config.people
    with pytest.raises(ConfigError) as exc:
        parse_config({"repos": [" AKIAABCDEFGHIJ012345 "]})
    assert "repos[0]" in str(exc.value)
    assert "AKIAABCDEFGHIJ012345" not in str(exc.value)


def test_a_file_that_is_not_yaml_or_not_a_mapping(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="not valid YAML at line"):
        load_config(write_config(tmp_path, "people: [\n"))
    with pytest.raises(ConfigError, match="must be a mapping"):
        load_config(write_config(tmp_path, "- a\n- b\n"))
    assert load_config(write_config(tmp_path, "")).default_persona == "opus"


def test_a_person_in_developer_tokens_must_be_in_people(tmp_path: Path) -> None:
    path = write_config(tmp_path, CONFIG)
    with pytest.raises(ConfigError) as exc:
        settings_from_env(env_for(path, DEVELOPER_TOKENS="alex=t1,zoe=zoe-secret-token"))
    message = str(exc.value)
    assert "DEVELOPER_TOKENS" in message and "zoe" in message
    assert "zoe-secret-token" not in message and "t1" not in message


@pytest.mark.parametrize(
    ("env", "key"),
    [
        ({"DEVELOPER_TOKENS": "alex"}, "DEVELOPER_TOKENS"),
        ({"DEVELOPER_TOKENS": "Alex=t1"}, "DEVELOPER_TOKENS"),
        ({"DEVELOPER_TOKENS": "alex=t1,alex=t2"}, "DEVELOPER_TOKENS"),
        ({"DEVELOPER_TOKENS": "alex=same-secret,mia=same-secret"}, "DEVELOPER_TOKENS"),
        ({"DEVELOPER_TOKENS": "alex=same-secret", "ADDON_TOKEN": "same-secret"}, "ADDON_TOKEN"),
        ({"CHANNELS_URL": "http://channels:8000"}, "JOSHUA_TOKEN_DEVELOPER"),
        ({"JOSHUA_TOKEN_DEVELOPER": "same-secret"}, "CHANNELS_URL"),
        (
            {"CHANNELS_URL": "channels:8000", "JOSHUA_TOKEN_DEVELOPER": "same-secret"},
            "CHANNELS_URL",
        ),
        ({"WORKER_RUNTIME": "podman"}, "WORKER_RUNTIME"),
        ({"TASKS_URL": "tasks:8000"}, "TASKS_URL"),
        ({"CORE_URL": "joshua-core:8000"}, "CORE_URL"),
        ({"GATEWAY_URL": "joshua-gateway:8000"}, "GATEWAY_URL"),
    ],
)
def test_a_bad_environment_names_the_variable(tmp_path: Path, env: dict, key: str) -> None:
    path = write_config(tmp_path, CONFIG)
    with pytest.raises(ConfigError) as exc:
        settings_from_env(env_for(path, **env))
    assert key in str(exc.value)
    assert "same-secret" not in str(exc.value)


def test_a_runtime_that_is_not_in_the_release_stops_the_start(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(config_module, "IMPLEMENTED_RUNTIMES", frozenset({"stub", "docker"}))
    with pytest.raises(ConfigError) as exc:
        settings_from_env(
            {"DEVELOPER_CONFIG": str(tmp_path / "x.yaml"), "WORKER_RUNTIME": "kubernetes"}
        )
    assert "the kubernetes runtime is not in this release; use one of docker, stub" in str(
        exc.value
    )


@pytest.mark.parametrize("runtime", ["docker", "kubernetes"])
def test_a_container_runtime_needs_a_worker_image(tmp_path: Path, runtime: str) -> None:
    env = {"DEVELOPER_CONFIG": str(tmp_path / "x.yaml"), "WORKER_RUNTIME": runtime}
    with pytest.raises(
        ConfigError, match=f"WORKER_IMAGE is required when WORKER_RUNTIME is {runtime}"
    ):
        settings_from_env(env)
    settings = settings_from_env({**env, "WORKER_IMAGE": "example/worker:1"})
    assert settings.worker_runtime == runtime


def test_the_default_image_of_a_run_is_the_base_image() -> None:
    """The compose file and the chart values run a task in the base image."""
    compose = yaml.safe_load((ADDON_DIR / "docker-compose.yml").read_text())
    default = compose["services"]["developer"]["environment"]["WORKER_IMAGE"]
    assert default.startswith(f"${{WORKER_IMAGE:-{BASE_IMAGE}:")
    values = yaml.safe_load((ADDON_DIR / "values.yaml").read_text())
    assert values["env"]["WORKER_IMAGE"].startswith(f"{BASE_IMAGE}:")


def test_your_own_image_takes_the_place_of_the_base_image(tmp_path: Path) -> None:
    """WORKER_IMAGE is the image of a run, so your own image on the base one wins."""
    env = {"DEVELOPER_CONFIG": str(tmp_path / "x.yaml"), "WORKER_RUNTIME": "docker"}
    settings = settings_from_env({**env, "WORKER_IMAGE": " ghcr.io/you/my-worker:2026-11-13 "})
    assert settings.worker_image == "ghcr.io/you/my-worker:2026-11-13"


def test_the_worker_start_grace_comes_from_the_environment(tmp_path: Path) -> None:
    base = {"DEVELOPER_CONFIG": str(tmp_path / "x.yaml")}
    assert settings_from_env(base).worker_start_grace_s == 600
    assert settings_from_env({**base, "WORKER_START_GRACE_S": " 900 "}).worker_start_grace_s == 900
    for bad in ("0", "-5", "ten", "1.5"):
        with pytest.raises(ConfigError, match="WORKER_START_GRACE_S"):
            settings_from_env({**base, "WORKER_START_GRACE_S": bad})


def test_the_fake_session_switch_comes_from_the_environment(tmp_path: Path) -> None:
    base = {
        "DEVELOPER_CONFIG": str(tmp_path / "x.yaml"),
        "WORKER_RUNTIME": "docker",
        "WORKER_IMAGE": "example/worker:1",
    }
    assert settings_from_env(base).worker_fake_session == ""
    for mode in ("1", "ask"):
        assert settings_from_env({**base, "WORKER_FAKE_SESSION": mode}).worker_fake_session == mode
    with pytest.raises(ConfigError, match="WORKER_FAKE_SESSION must be empty, 1, or ask"):
        settings_from_env({**base, "WORKER_FAKE_SESSION": "yes"})
    with pytest.raises(ConfigError, match="only when WORKER_RUNTIME is docker"):
        settings_from_env({**base, "WORKER_RUNTIME": "kubernetes", "WORKER_FAKE_SESSION": "1"})
    with pytest.raises(ConfigError, match="only when WORKER_RUNTIME is docker"):
        settings_from_env(
            {"DEVELOPER_CONFIG": base["DEVELOPER_CONFIG"], "WORKER_FAKE_SESSION": "1"}
        )


def test_the_kubernetes_settings_come_from_the_environment(tmp_path: Path) -> None:
    base = {"DEVELOPER_CONFIG": str(tmp_path / "x.yaml")}
    defaults = settings_from_env(base)
    assert (defaults.pod_namespace, defaults.worker_image_pull_secret) == ("", "")
    assert defaults.worker_image_pull_policy == "IfNotPresent"
    settings = settings_from_env(
        {**base, "POD_NAMESPACE": " joshua ", "WORKER_IMAGE_PULL_SECRET": "ghcr-pull"}
    )
    assert settings.pod_namespace == "joshua"
    assert settings.worker_image_pull_secret == "ghcr-pull"


def test_the_image_pull_policy_comes_from_the_environment(tmp_path: Path) -> None:
    base = {"DEVELOPER_CONFIG": str(tmp_path / "x.yaml")}
    for policy in ("Always", "IfNotPresent", "Never"):
        settings = settings_from_env({**base, "WORKER_IMAGE_PULL_POLICY": f" {policy} "})
        assert settings.worker_image_pull_policy == policy
    with pytest.raises(
        ConfigError, match="WORKER_IMAGE_PULL_POLICY must be one of Always, IfNotPresent, Never"
    ):
        settings_from_env({**base, "WORKER_IMAGE_PULL_POLICY": "always"})


def test_the_extra_worker_environment_takes_variable_names_only(tmp_path: Path) -> None:
    path = write_config(tmp_path, {**CONFIG, "worker": {"env": {"PIP_INDEX_URL": "http://pypi"}}})
    settings = settings_from_env(env_for(path))
    assert settings.config.worker.env == {"PIP_INDEX_URL": "http://pypi"}
    bad = write_config(tmp_path, {**CONFIG, "worker": {"env": {"pip index url": "http://pypi"}}})
    with pytest.raises(ConfigError, match="worker.env"):
        settings_from_env(env_for(bad))


def test_a_reserved_name_in_the_extra_worker_environment_stops_the_start(tmp_path: Path) -> None:
    for name in ("TASK_TOKEN", "MANAGER_URL", "HOME", "NO_PROXY"):
        path = write_config(
            tmp_path, {**CONFIG, "worker": {"env": {name: "x", "PIP_INDEX_URL": "http://pypi"}}}
        )
        with pytest.raises(ConfigError, match=f"worker.env.*{name} is reserved"):
            settings_from_env(env_for(path))


def test_the_worker_settings_come_from_the_environment(tmp_path: Path) -> None:
    base = {"DEVELOPER_CONFIG": str(tmp_path / "x.yaml")}
    defaults = settings_from_env(base)
    assert defaults.manager_host == "developer"
    assert defaults.worker_network == "developer_workers"
    assert defaults.public_network == "bridge"
    assert defaults.docker_host == ""
    assert defaults.claude_token == ""
    settings = settings_from_env(
        {
            **base,
            "CLAUDE_CODE_OAUTH_TOKEN": "claude-secret-value",
            "MANAGER_HOST": "dev-manager",
            "WORKER_NETWORK": "w",
            "PUBLIC_NETWORK": "p",
            "DOCKER_HOST": "tcp://docker-socket-proxy:2375",
        }
    )
    assert settings.claude_token == "claude-secret-value"
    assert "claude-secret-value" not in repr(settings)
    assert settings.manager_host == "dev-manager"
    assert (settings.worker_network, settings.public_network) == ("w", "p")
    assert settings.docker_host == "tcp://docker-socket-proxy:2375"
    with pytest.raises(ConfigError, match="MANAGER_HOST"):
        settings_from_env({**base, "MANAGER_HOST": "http://x/"})


def test_parse_tokens() -> None:
    assert parse_tokens("") == {}
    assert parse_tokens(" alex = t1 , mia=t2 ,") == {"alex": "t1", "mia": "t2"}


def test_git_ca_bundle_must_be_a_file(tmp_path: Path) -> None:
    base = {"DEVELOPER_CONFIG": str(tmp_path / "x.yaml")}
    assert settings_from_env(base).git_ca_bundle == ""
    bundle = tmp_path / "ca.pem"
    bundle.write_text("fake", encoding="utf-8")
    assert settings_from_env({**base, "GIT_CA_BUNDLE": str(bundle)}).git_ca_bundle == str(bundle)
    with pytest.raises(ConfigError, match="GIT_CA_BUNDLE must be the path of a file"):
        settings_from_env({**base, "GIT_CA_BUNDLE": str(tmp_path / "missing.pem")})
