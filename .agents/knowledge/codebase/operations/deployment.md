# 배포·환경

## Scope

Docker image, 배포 대상(main=OCI), production 승격 경계, health·rollback과 환경 설정 경계를 설명한다. dev(EC2)·AgentCore 배포는 AWS 계정 삭제(2026-11-29)로 제거됐다.

## Read When

- Dockerfile, GitHub Actions를 바꿀 때
- port, worker, health, architecture, runtime env를 바꿀 때
- 배포·rollback 실패를 진단할 때

## Authoritative Sources

- `Dockerfile`, `.dockerignore`
- `.github/workflows/deploy-oci.yml`, `pr-main-guard.yml`
- `docs/github/main-ruleset.example.json`
- `app/api/agentcore.py`, `app/core/inflight.py`, `app/core/config.py`
- `tests/scripts/**`, `tests/api/test_agentcore_endpoint.py`, `tests/api/test_server_lifecycle.py`

## Current Implementation

### Image

Dockerfile은 amd64·arm64 공용이고 platform은 workflow가 결정한다(OCI는 `linux/arm64`). host `0.0.0.0`, port `8080`은 OCI compose·nginx 계약이 기대하는 값이다. builder는 pinned uv image에서 `uv sync --locked --no-dev`로 `.venv`를 만들고 runtime은 `python:3.14-slim` 위에 dependency, `app/`, version 조회용 `pyproject.toml`만 복사한다.

`.dockerignore`는 deny-all 뒤 `app`, `pyproject.toml`, `uv.lock`만 허용하므로 `.env`, data, docs, tests, IDE·cache가 build context에 들어가지 않는다. runtime은 uid/gid 10001 non-root이며 app path 쓰기 권한을 주지 않는다.

image default는 prod/json/bedrock/v1이고 환경별 model, App Server URL, Langfuse credential은 runtime environment가 덮어쓴다. healthcheck는 추가 HTTP tool 없이 raw socket으로 8080 `/ping`의 200을 확인한다. Uvicorn worker option을 추가하지 않는다.

### branch별 배포 대상

`main` push가 `deploy-oci.yml`로 **사용자 트래픽을 받는 OCI**에 배포한다(#211). App Server prod는 OCI의 AI 컨테이너를 HTTP로 부른다(2026-11-23부터). OCI 경로는 AWS를 쓰지 않는다.

AWS 계정이 2026-11-29 삭제돼 dev(EC2) 배포 `deploy-ec2.yml`, AgentCore 배포 `deploy-production.yml`과 전용 script(`scripts/deploy-ec2.sh`·`scripts/prune_ecr_images.py`)를 제거했다. dev 배포 환경은 없다. `rollback-production.yml`과 AWS 절차 문서(`docs/deploy-production.md`·`docs/deploy-ec2.md`·`docs/deploy-agentcore.md`·`docs/agentcore-cutover-manual.md`)는 기록으로 남아 있지만 AWS가 없어 실행할 수 없다.

### 설정 공급원

비밀과 환경별 값은 `SECRETS_BUNDLE_NAME`이 가리키는 Secrets Manager 시크릿 하나에 JSON 객체로 둘 수 있다(#30). 이름이 비면 AWS를 호출하지 않는다. 번들은 `Settings`의 값 공급원으로 붙어 **환경변수·`.env`보다 우선**하고, 번들에 없는 키만 환경변수 → `.env` → `config.py` 기본값으로 내려간다. `SECRETS_BUNDLE_NAME`과 `AGENT_VERSION`은 번들에 넣지 않는다(부트스트랩·배포 주입값). OCI prod는 번들을 쓰지 않는다(아래).

### OCI 배포 (main → OCI prod, #211)

`deploy-oci.yml`은 `main` push(image 입력 path만)와 수동 실행으로 동작한다. build job은 `ubuntu-24.04-arm`에서 native로 빌드해 GHCR 공개 패키지(`laimory-ai`)에 commit SHA tag로 push하고 `org.opencontainers.image.revision` label을 붙인다. deploy job은 `main`에서만, Environment `prod-oci`(OCI 접속 키)로 실행한다. GitHub OIDC 기반 Tailscale 임시 기기로 host에 붙어 forced command `deploy <sha> <digest>`를 한 번 보낸다. 수동 `action=deploy`는 `main` 이력에 있는 commit만 받고(다른 브랜치를 `build-only`로 빌드한 image를 실수로 올리는 것을 막는다. SHA만 보므로 image 내용까지 보장하지는 않는다), `build-only`는 배포와 다른 concurrency group을 써서 대기 중인 `main` 배포를 밀어내지 않는다.

교체는 host의 `laimory-deploy`(Laimory-server 저장소 `deploy/oci/deploy`)가 blue/green으로 한다. 새 색의 `/ping`이 200이면 nginx upstream을 옮기고, 새 색이 실제로 응답함을 확인한 뒤 옛 색에 SIGTERM을 보내 최대 300초 기다린다. uvicorn은 SIGTERM 뒤 새 연결만 닫고 진행 중인 background 처리를 끝까지 기다리므로, 접수한 작업은 옛 색이 마친다(`--timeout-graceful-shutdown`을 주면 이 전제가 깨진다). 실패하면 옛 색이 계속 서빙한다. App Server의 접수에는 재시도가 없어 중단 교체를 쓰지 않는다.

배포 확인은 `/ping`과 image digest만 쓰고 AI 호출을 보내지 않는다. 두 색은 `AGENT_VERSION=<sha>`로 로그 version·Langfuse release가 갈린다. prod 값은 host `ai.env`와 compose가 소유하고 secret bundle을 쓰지 않는다(`SECRETS_BUNDLE_NAME` 빈 값).

저장소 변수 `DEPLOY_PAUSED=true`면 push 빌드·배포를 건너뛴다(수동 실행은 통과). 되돌리기는 host의 `laimory-deploy rollback ai`(직전 배포가 성공했을 때) 또는 `action=deploy`로 이전 SHA 재배포다. Environment·변수·GHCR 공개 설정과 host 설치는 저장소 밖에 있어 workflow 존재만으로 활성화를 뜻하지 않는다.

활성화 설정은 Laimory-server `deploy/oci/deploy/README.md`를 따르되 AI 값으로 바꾼다. Environment는 `prod-oci`(배포 브랜치 `main`만)이고, Secrets `OCI_DEPLOY_SSH_KEY`·`OCI_DEPLOY_HOST`·`OCI_DEPLOY_KNOWN_HOSTS`와 Variables `TS_OAUTH_CLIENT_ID`·`TS_AUDIENCE`를 저장소가 아닌 이 Environment에 둔다. SSH 키는 host에서 `laimory-deploy-gate ai`에 묶인 AI 전용 키다(서버 키를 쓰면 host가 서버 image 저장소에서 AI digest를 찾다 실패한다). Tailscale federated identity의 subject는 `repo:soma17th-369/Laimory-AI:environment:prod-oci`다. GHCR 패키지는 첫 push 때 비공개로 생기므로 첫 실행은 `build-only` → `laimory-ai` 패키지 공개 전환 → host 익명 pull 확인 → `DEPLOY_PAUSED` 해제 순서로 한다.

### production 승격 경계

`main` 직접 push 차단과 PR 필수는 GitHub ruleset이, source branch가 `dev`인지는 `pr-main-guard.yml`이 검사한다. 두 번째는 ruleset의 required status check로 등록해야 merge를 막는다. check 이름은 job `name` 문자열이므로 workflow와 ruleset이 함께 움직여야 한다. ruleset·Environment·변수·secret은 저장소가 아니라 GitHub 설정이다.

## Invariants

- 배포 경로는 `main` push → OCI 하나다. OCI는 arm64다.
- OCI 배포의 공개 로그에는 고정 문구·SHA·digest만 남긴다. container log와 환경변수를 출력하지 않는다.
- image에 environment-specific secret·URL을 굽지 않는다.
- 8080 `/ping` 계약을 바꾸면 OCI compose healthcheck·nginx·host 배포 스크립트(Laimory-server)와 함께 바꾼다.

## Known Gaps

- 배포 전 unit/integration test gate가 workflow에 없다.
- dev 배포 환경이 없다(AWS 계정 삭제).

## Update When

배포 대상과 branch 대응, branch/path trigger, platform, image contents/default, port/worker/health, env·secret 위치와 이름 규칙, rollback, production 승격 규칙(ruleset·required check)이 바뀔 때 갱신한다.

## Validation

- `uv run pytest tests/scripts tests/api/test_agentcore_endpoint.py tests/api/test_server_lifecycle.py -q`
- `docker build -t laimory-ai:local .`
- `docker run --rm -p 8080:8080 --env-file <safe-local-env> laimory-ai:local` 후 `/ping`
- `rg -n "branches:|paths:|workflow_dispatch|platforms:|concurrency:|environment:" .github/workflows`
- `uv run pytest tests/scripts/test_workflow_contracts.py -q`

