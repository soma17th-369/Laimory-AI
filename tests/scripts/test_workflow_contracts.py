"""배포 workflow 의 정적 계약을 검증한다 (이슈 #90).

여기서 고정하는 것들은 **틀려도 CI 가 초록으로 통과하고, 운영에서만 드러난다.**

- production job 에 `environment` 가 빠지면 승인 게이트와 전용 자격증명이 통째로 없어진다.
- PR guard 의 job 이름을 바꾸면 ruleset 의 필수 check 이름과 어긋나 보호가 조용히 풀린다.

두 가지 다 사람이 눈으로 보기 어려운 자리라 여기서 형태를 고정한다.
"""

from pathlib import Path

import pytest

yaml = pytest.importorskip("yaml")

WORKFLOWS = Path(__file__).parents[2] / ".github" / "workflows"

ROLLBACK_PRODUCTION = WORKFLOWS / "rollback-production.yml"
PR_MAIN_GUARD = WORKFLOWS / "pr-main-guard.yml"
DEPLOY_OCI = WORKFLOWS / "deploy-oci.yml"

#: ruleset 의 required status check `context` 와 **글자 그대로** 같아야 한다.
#: docs/github/main-ruleset.example.json 과 docs/deploy-production.md §3.2 참고.
REQUIRED_CHECK_NAME = "dev 브랜치에서 온 PR 인지 확인"

#: production 환경 이름. OIDC trust policy 의 `sub` 에도 이 값이 들어간다.
PRODUCTION_ENVIRONMENT = "production"


def _load(path: Path) -> dict:
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def _triggers(workflow: dict) -> dict:
    # YAML 1.1 은 따옴표 없는 `on` 을 boolean True 로 읽는다. 두 키를 모두 본다.
    return workflow.get("on") or workflow[True]


@pytest.fixture(scope="module")
def rollback_production() -> dict:
    return _load(ROLLBACK_PRODUCTION)


@pytest.fixture(scope="module")
def pr_main_guard() -> dict:
    return _load(PR_MAIN_GUARD)


# --- trigger 경계 -------------------------------------------------------------


def test_pr_guard_runs_on_base_change(pr_main_guard) -> None:
    """`edited` 가 없으면 base 를 나중에 main 으로 바꿔 검사를 건너뛸 수 있다."""

    triggers = _triggers(pr_main_guard)

    assert triggers["pull_request"]["branches"] == ["main"]
    assert "edited" in triggers["pull_request"]["types"]
    assert "synchronize" in triggers["pull_request"]["types"]


# --- 승인 게이트와 자격증명 경계 -----------------------------------------------


@pytest.mark.parametrize(
    "fixture_name",
    ["rollback_production"],
)
def test_production_jobs_declare_the_environment(fixture_name, request) -> None:
    """AWS 를 만지는 job 은 전부 environment 아래 있어야 한다.

    environment 를 선언한 job 만 승인 게이트에 걸리고 production 자격증명을 받는다.
    """

    workflow = request.getfixturevalue(fixture_name)

    for name, job in workflow["jobs"].items():
        assert job.get("environment") == PRODUCTION_ENVIRONMENT, (
            f"{fixture_name} 의 job '{name}' 에 environment 가 없다"
        )


def test_pr_guard_needs_no_credentials(pr_main_guard) -> None:
    """fork PR 에서도 도는 워크플로다. 쓰기 권한과 OIDC 를 갖지 않는다."""

    assert pr_main_guard["permissions"] == {"contents": "read"}

    body = PR_MAIN_GUARD.read_text(encoding="utf-8")
    assert "secrets." not in body
    assert "configure-aws-credentials" not in body


# --- ruleset 과 맞물리는 이름 --------------------------------------------------


def test_required_check_name_is_pinned(pr_main_guard) -> None:
    """ruleset 의 required status check `context` 와 같은 문자열이어야 한다."""

    jobs = pr_main_guard["jobs"]

    assert len(jobs) == 1, "job 이 늘면 어느 것이 필수 check 인지 모호해진다"
    assert next(iter(jobs.values()))["name"] == REQUIRED_CHECK_NAME


def test_pr_guard_allows_only_dev_or_hotfix_from_same_repository() -> None:
    """main 일반 승격과 긴급 수정 경로만 허용한다."""

    body = PR_MAIN_GUARD.read_text(encoding="utf-8")

    assert '"${HEAD_REPO}" != "${BASE_REPO}"' in body
    assert '[ "${HEAD_REF}" != "dev" ] && [ "${HEAD_REF}" != "hotfix" ]' in body


def test_ruleset_example_matches_the_guard_job_name() -> None:
    """예시 payload 와 workflow 가 어긋나면 필수 check 가 영원히 대기한다."""

    import json

    payload = json.loads(
        (Path(__file__).parents[2] / "docs" / "github" / "main-ruleset.example.json")
        .read_text(encoding="utf-8")
    )

    rules = {rule["type"]: rule for rule in payload["rules"]}

    # main 직접 push 차단은 pull_request 규칙이 담당한다.
    assert "pull_request" in rules
    assert payload["conditions"]["ref_name"]["include"] == ["refs/heads/main"]
    assert payload["enforcement"] == "active"

    contexts = [
        check["context"]
        for check in rules["required_status_checks"]["parameters"][
            "required_status_checks"
        ]
    ]
    assert REQUIRED_CHECK_NAME in contexts


# --- OCI 배포 (#211) -----------------------------------------------------------


@pytest.fixture(scope="module")
def deploy_oci() -> dict:
    return _load(DEPLOY_OCI)


def test_oci_deploys_only_from_main(deploy_oci) -> None:
    triggers = _triggers(deploy_oci)

    assert set(triggers) == {"push", "workflow_dispatch"}
    assert triggers["push"]["branches"] == ["main"]
    assert triggers["push"]["paths"] == [
        "app/**",
        "Dockerfile",
        ".dockerignore",
        "pyproject.toml",
        "uv.lock",
        ".github/workflows/deploy-oci.yml",
    ]
    assert "github.ref == 'refs/heads/main'" in deploy_oci["jobs"]["deploy"]["if"]


def test_oci_push_honors_the_pause_switch(deploy_oci) -> None:
    """스위치가 켜져 있으면 빌드도 배포도 하지 않는다. 수동 실행은 통과한다."""

    build, deploy = deploy_oci["jobs"]["build"], deploy_oci["jobs"]["deploy"]

    assert "github.event_name == 'push' && vars.DEPLOY_PAUSED != 'true'" in build["if"]
    assert "github.event_name == 'push' && needs.build.result == 'success'" in deploy["if"]


def test_oci_cancelling_a_run_stops_the_deploy(deploy_oci) -> None:
    """always() 는 실행을 취소해도 참이라, 대기 중인 수동 deploy 를 취소해도 host 에 명령이 간다."""

    condition = deploy_oci["jobs"]["deploy"]["if"]

    assert condition.startswith("!cancelled() &&")
    assert "always()" not in condition


def test_oci_does_not_share_credentials_with_agentcore(deploy_oci) -> None:
    """Environment 를 공유하면 OIDC subject 가 같아져 서로의 자격증명을 얻는다."""

    jobs = deploy_oci["jobs"]

    assert "environment" not in jobs["build"]
    assert jobs["deploy"]["environment"] == "prod-oci"
    assert deploy_oci["concurrency"]["cancel-in-progress"] is False
    body = DEPLOY_OCI.read_text(encoding="utf-8")
    for name in ("AWS_DEPLOY_ROLE_ARN", "configure-aws-credentials", "AGENTCORE", "ECR"):
        assert name not in body


def test_oci_jobs_hold_only_the_permissions_they_need(deploy_oci) -> None:
    jobs = deploy_oci["jobs"]

    assert deploy_oci["permissions"] == {"contents": "read"}
    assert jobs["build"]["permissions"] == {"contents": "read", "packages": "write"}
    assert jobs["deploy"]["permissions"] == {"contents": "read", "id-token": "write"}


def test_oci_tailscale_uses_workload_identity_and_is_pinned(deploy_oci) -> None:
    """장기 secret 없이 임시 기기로 붙는다. build 결과도 prod 에 가므로 모든 job 의 action 을 커밋으로 고정한다."""

    steps = deploy_oci["jobs"]["deploy"]["steps"]
    uses = [
        step["uses"] for job in deploy_oci["jobs"].values() for step in job["steps"] if "uses" in step
    ]
    tailscale = next(step["with"] for step in steps if step.get("uses", "").startswith("tailscale/"))

    assert all(len(use.rsplit("@", 1)[1]) == 40 for use in uses)
    assert tailscale["tags"] == "tag:ci"
    assert "audience" in tailscale
    assert "authkey" not in tailscale and "oauth-secret" not in tailscale


def test_oci_deploy_sends_one_verified_command(deploy_oci) -> None:
    """host key 를 검증하고 배포 명령을 한 번만 보낸다. 저장소가 PUBLIC 이라 추적 출력을 켜지 않는다."""

    ssh = next(
        step for step in deploy_oci["jobs"]["deploy"]["steps"] if "ssh -i" in step.get("run", "")
    )
    runs = "\n".join(
        step.get("run", "") for job in deploy_oci["jobs"].values() for step in job["steps"]
    )

    assert ssh["run"].count('"deploy $SHA $DIGEST"') == 1
    assert "StrictHostKeyChecking=yes" in ssh["run"]
    assert all("secrets." in ssh["env"][name] for name in ("SSH_KEY", "HOST", "KNOWN_HOSTS"))
    assert "${{" not in runs
    assert "set -x" not in runs and "set -eux" not in runs


def test_oci_builds_native_arm64_with_revision_label(deploy_oci) -> None:
    """host 는 revision label 이 요청 SHA 와 다르면 배포하지 않는다."""

    build = deploy_oci["jobs"]["build"]
    run = next(step["run"] for step in build["steps"] if "run" in step)

    assert build["runs-on"] == "ubuntu-24.04-arm"
    assert "org.opencontainers.image.revision=$GITHUB_SHA" in run


def test_oci_build_only_does_not_displace_a_pending_deploy(deploy_oci) -> None:
    """대기 슬롯이 1개라 같은 group 이면 build-only 가 대기 중인 main 배포를 밀어낸다."""

    assert "inputs.action == 'build-only'" in deploy_oci["concurrency"]["group"]


def test_oci_manual_deploy_accepts_only_commits_on_main(deploy_oci) -> None:
    """다른 브랜치를 build-only 로 빌드한 image 를 수동 deploy 로 올리지 못하게 main 이력을 확인한다."""

    steps = deploy_oci["jobs"]["deploy"]["steps"]
    checkout = next(step for step in steps if step.get("uses", "").startswith("actions/checkout@"))
    resolve = next(step["run"] for step in steps if step.get("name") == "Resolve image")

    assert checkout["with"] == {"fetch-depth": 0, "persist-credentials": False}
    assert 'git merge-base --is-ancestor "$sha" "$GITHUB_SHA"' in resolve
