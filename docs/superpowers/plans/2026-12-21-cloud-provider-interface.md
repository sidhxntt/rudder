# Cloud Provider Interface Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: use
> superpowers:subagent-driven-development (recommended) or
> superpowers:executing-plans to implement this plan task by task. Steps use
> checkbox (`- [ ]`) syntax for tracking. Each work package (WP) is one pull
> request, unless its section says otherwise.

**Goal:** Put every cloud-specific branch of the Rudder control plane behind
one `CloudProvider` interface. Keep Kind and GKE behaviour identical. Add EKS
and AKS providers, AWS and Azure Terraform roots, and read-only leftovers
scripts. Nothing is ever applied to a cloud by an agent.

**Design:**
[2026-12-21-cloud-provider-interface-design.md](../specs/2026-12-21-cloud-provider-interface-design.md).
Read it first. It fixes the interface, the type names, the settings names, the
Terraform layout and the risks. This plan does not repeat them.

**Tech stack:** Python 3.12, FastAPI, pydantic-settings, kubernetes-asyncio,
httpx (`MockTransport` for tests), pytest, Terraform (`hashicorp/aws`,
`hashicorp/azurerm`), Bash, CloudNativePG (CNPG), cert-manager, ExternalDNS
and rootless BuildKit.

---

## Hard rules for every work package

1. **Zero cloud cost.** Never run `gcloud`, `aws` or `az`. Never run
   `terraform plan`, `apply`, `import`, `state` or `destroy`, and never run
   `init` with a backend. The only allowed Terraform commands are
   `terraform fmt`, `terraform init -backend=false`, `terraform validate` and
   `terraform providers lock`. These download providers but touch no account.
2. **Never read or print** `.env`, `*.pem` or kubeconfig files. Using `kubectl`
   against the local Kind cluster for `make verify-kind` is allowed; printing
   its config is not.
3. **Stay inside your owned files.** If a change outside them seems necessary,
   stop and report it. Do not edit the file.
4. **Doc honesty.** AWS and Azure may be called **Implemented** (code plus
   contract tests). Never call them **Verified**. Only an owner-run paid
   session can produce that label.
5. **No dynamic plugin loading.** Providers are plain modules selected by the
   static `match` in `runtime/targets.py`.

## Gates

| Gate | Command |
|---|---|
| **G-CP** (control plane) | `cd control-plane && uv sync --locked --all-extras && uv run ruff check . && uv run pytest -q` |
| **G-TF-AWS** | `terraform fmt -check -recursive infra/aws/terraform && terraform -chdir=infra/aws/terraform init -backend=false -reconfigure && terraform -chdir=infra/aws/terraform validate` |
| **G-TF-AZ** | the same for `infra/azure/terraform` |
| **G-TF-GCP** (unchanged) | the same for `infra/gcp/terraform` |
| **G-SH** | `find scripts infra -type f -name '*.sh' -print0 \| xargs -0 -n1 bash -n` (plus `shellcheck` on new scripts if it is installed) |
| **G-KIND** (local, free) | `make kind-up && make kind-control-plane && make verify-kind` on a fresh local Kind cluster |
| **G-UNCHANGED-TESTS** | `git diff --name-status origin/main -- control-plane/tests` shows only `A` (added) lines |

## Dependency graph and file ownership

```text
                ┌──────── WP2  EKS provider ───────┐
WP1 (blocking) ─┼──────── WP3  AKS provider ───────┼──▶ WP5 integration + docs ──▶ owner-run sessions
 1A extract     │                                  │
 1B scaffold    │  WP4a AWS foundation   ──────────┤   (WP4a/4b/4c touch no Python source; they may
                │  WP4b Azure foundation ──────────┤    start as soon as the spec merges)
                └  WP4c BuildKit component ────────┘
```

| WP | Depends on | Owns (creates or edits; nobody else touches these files) |
|---|---|---|
| WP1 | spec | `control-plane/rudder_cp/config.py`, `rudder_cp/main.py`, `rudder_cp/backup_broker.py`, `rudder_cp/runtime/targets.py`, `rudder_cp/runtime/kubernetes.py`, `rudder_cp/runtime/providers/{__init__,base,kind,gke}.py`, the **stubs** `rudder_cp/runtime/providers/{eks,aks}.py`, `rudder_cp/services/{builder,deploy,rollbacks}.py`, `.env.example`, new tests `control-plane/tests/test_provider_*.py`, `test_backup_object_store_rendering.py`, `test_buildkit_registry_auth.py` |
| WP2 | WP1 | `rudder_cp/runtime/providers/eks.py` (replaces the stub), `rudder_cp/runtime/providers/aws_api.py`, `control-plane/tests/test_eks_provider_*.py`, `control-plane/tests/test_eks_sigv4.py` |
| WP3 | WP1 | `rudder_cp/runtime/providers/aks.py` (replaces the stub), `rudder_cp/runtime/providers/azure_api.py`, `control-plane/tests/test_aks_provider_*.py` |
| WP4a | spec | `infra/aws/**`, `scripts/aws-leftovers.sh`, `docs/eks-operations.md`, `control-plane/tests/test_aws_infra_*.py` |
| WP4b | spec | `infra/azure/**`, `scripts/azure-leftovers.sh`, `docs/aks-operations.md`, `control-plane/tests/test_azure_infra_*.py` |
| WP4c | spec | `infra/kubernetes/buildkit/**`, `control-plane/tests/test_buildkit_platform_contract.py` |
| WP5 | WP1-WP4c | `.github/workflows/ci.yml`, `Makefile`, `docs/multi-cloud.md`, `docs/architecture.md`, `docs/index.md`, `docs/configuration.md`, `docs/conclusion.md`, `docs/tech-stack.md`, `docs/overview.md`, `docs/_Sidebar.md`, `scripts/render-github-wiki.mjs`, `README.md` |

Test-file prefixes keep ownership clear: `test_eks_provider_*` and
`test_aks_provider_*` are Python providers; `test_aws_infra_*` and
`test_azure_infra_*` are infrastructure. Existing files under
`control-plane/tests/` are **read-only for every WP**.

Not owned by anyone in this program, and not to be edited: `infra/gcp/**`,
`infra/kubernetes/platform/**`, `infra/kind/**`, `scripts/gcp-leftovers.sh`,
`docs/gke-operations.md`, every existing test, and
`rudder_cp/runtime/backup_identity.py`.

**`PRODUCT.md` is out of scope for every WP, including WP5.** The owner has an
uncommitted local deletion of it and has not decided what to do with it. Do
not edit, restore, delete or stage it. If a sweep finds a stale claim in it,
report the claim instead of changing the file.

---

## WP1: Extract the interface, Kind and GKE providers (blocking)

Deliver this as two pull requests, merged in order. **1A must be a pure
refactor.**

### WP1A: Extraction with zero behaviour change

**Files:**
- Create: `control-plane/rudder_cp/runtime/providers/__init__.py`, `base.py`, `kind.py`, `gke.py`
- Modify: `control-plane/rudder_cp/runtime/targets.py`, `runtime/kubernetes.py`, `services/builder.py`, `services/deploy.py`, `services/rollbacks.py`, `backup_broker.py`, `main.py`
- Create tests: `control-plane/tests/test_provider_characterisation.py`, `control-plane/tests/test_provider_interface.py`

- [ ] **Step 1: Record the baseline.** On a clean `origin/main` checkout, run
  G-CP and G-KIND. Record the pytest pass count and the `verify-kind` result
  in the PR description.
- [ ] **Step 2: Write characterisation tests against today's code, before
  any refactor.** In `test_provider_characterisation.py`, use local fakes (copy
  the minimal fake API pattern from `tests/test_kubernetes_runtime.py`; do not
  import from it). Snapshot these as literal expected dicts:
  - `runtime_settings_from(Settings(...))` for a Kind settings fixture with
    MinIO S3, and for a GKE fixture with GCS ready. Compare every field.
  - The CNPG `Cluster` body, the `<name>-backup-egress` NetworkPolicy, the S3
    Secret (Kind) and the CNPG ServiceAccount with its annotation (GKE)
    produced by `KubernetesRuntime` for one managed-PostgreSQL release. Also
    record the call order: SA creation, then broker binding, then the
    Cluster.
  - `build_image` dispatch: GKE calls `_cloud_build` and returns `repo@digest`;
    Kind calls `_buildctl` whose `--output` contains `registry.insecure=true`
    and returns `repo:sha`.
  - `_kubernetes_accounting_anchor`: GKE creates or reuses `gke-runtime` with
    `{"runtime": "kubernetes", "accounting_only": True}`; Kind returns the
    healthy agent node.
  - `restore_immutable_deployment` on GKE rejects a tag reference with the
    current message.

  Run G-CP. The new tests must **pass on unchanged code**.
- [ ] **Step 3: Add `providers/base.py`.** Copy in the value types
  (`WorkloadPlacement`, `RegistryCredentials`, `EgressRule`,
  `StaticS3Credentials`, `BackupObjectStore`, `BackupIdentityBinder`) and the
  `CloudProvider` ABC exactly as in the spec. `runtime_settings()` builds
  `RuntimeSettings` from `workload_placement()`, `certificate_issuer()` and
  `backup_store()`, plus the neutral settings now set in
  `targets.py:13-62`.
- [ ] **Step 4: Add `providers/kind.py` and `providers/gke.py`.** Move
  `validate_gke_image` and `_SHA256_DIGEST` into `gke.py`. Keep
  `from rudder_cp.runtime.providers.gke import validate_gke_image` in
  `builder.py` as a re-export, because tests import it from there. The GKE
  `backup_store()` returns the GCS descriptor only when
  `settings.kubernetes_gcs_backup_ready` is true; the egress rules come
  verbatim from `kubernetes.py:1558-1589`. In 1A, keep GKE settings validation
  in `config.py`; it moves in 1B.
- [ ] **Step 5: Refactor `runtime/kubernetes.py`.** Add
  `backup_store: BackupObjectStore | None = None` to `RuntimeSettings`. Keep
  every legacy field and the properties `backup_configured`,
  `s3_backup_configured` and `gcs_backup_configured`. Add the property
  `effective_backup_store`, which derives the S3-compatible or GCS descriptor
  from the legacy fields when `backup_store` is `None`. Replace the
  S13-S17 branches with one descriptor-driven renderer:
  - `destinationPath`;
  - `endpointURL` (only if set);
  - the static-credential Secret (only if `static_credentials` is set);
  - `barman_credentials` merged into `barmanObjectStore`;
  - `serviceAccountTemplate` annotations;
  - `cluster_env` mapped to `spec.env`;
  - `egress` mapped to `V1NetworkPolicyEgressRule`, with `to=None` when
    `cidr is None`;
  - `requires_identity_binding`, which drives the SA-plus-broker step.

  Keep the user-visible message
  `"GCS PostgreSQL backups require the environment backup identity broker."`
  by building it as `f"{store.display_name} PostgreSQL backups require ..."`.
- [ ] **Step 6: Rewrite `runtime/targets.py`.** Add `cloud_provider(settings)`
  with the static `match` from the spec. The `eks` and `aks` arms raise
  `ValueError` in 1A, because the Literal does not include them yet. Keep
  `runtime_settings_from`, `backup_identity_broker_from` and
  `load_kubernetes_client` with unchanged signatures, delegating to the
  provider. `KindProvider.kubernetes_client` calls
  `AsyncKubernetesApi.from_kubeconfig`. The default calls `from_in_cluster`.
  Reference both through the class, so that
  `monkeypatch.setattr(targets.AsyncKubernetesApi, ...)` in
  `tests/test_gke_target.py` still works.
- [ ] **Step 7: Change the call sites** listed in the spec's "Call-site
  changes" table: `builder.py:157`, `:166` and `:575`; `deploy.py:213` and
  `:1028`; `rollbacks.py:63`. Leave `_cloud_build`, `_gcp_access_token`,
  `_upload_source_archive`, `_start_cloud_build`, `_cloud_build_id` and
  `_buildctl` in `builder.py`. Look them up as module globals at call time;
  tests monkeypatch them. Messages use `provider.display_name`, so the GKE
  text stays the same.
- [ ] **Step 8: Change `backup_broker.py`.** Add
  `broker_for_target(target, *, project_id, backup_service_account,
  iam_factory)` in `providers/__init__.py` and call it from
  `create_backup_identity_broker_app`. Keep the existing keyword arguments.
  The target comes from `os.environ.get("RUDDER_KUBERNETES_TARGET", "gke")`,
  so the default is GKE, as today.
- [ ] **Step 9: Change `main.py`.** In the startup path, call
  `cloud_provider(get_settings())` once and log `provider=<name>`.
- [ ] **Step 10: Add `test_provider_interface.py`.** `KindProvider` and
  `GkeProvider` instantiate. Every abstract member returns the type shown in
  the spec. A deliberately incomplete subclass raises `TypeError` on
  instantiation.
- [ ] **Step 11: Run the gates.** G-CP, G-UNCHANGED-TESTS and G-KIND (fresh
  Kind cluster). Compare with the Step 1 baseline: the pass count may only
  grow by the number of new tests.

**Acceptance:**
- Every existing test passes, and no existing test file changed.
- `make verify-kind` passes on a fresh cluster.
- `grep -rnE 'kubernetes_target *(==|!=) *"' control-plane/rudder_cp` matches
  only `config.py`.
- No `"gke"` string literal remains in `services/` or `runtime/kubernetes.py`,
  apart from comments.
- The characterisation snapshots are byte-identical before and after the
  refactor.
- The PR description lists any internal error string that was generalised.
  This is allowed only where no test or caller matches the text.

### WP1B: Scaffolding for EKS and AKS

**Files:**
- Modify: `control-plane/rudder_cp/config.py`, `runtime/providers/__init__.py`, `runtime/providers/gke.py`, `runtime/targets.py`, `runtime/kubernetes.py`, `services/builder.py`, `.env.example`
- Create: `control-plane/rudder_cp/runtime/providers/eks.py`, `aks.py` (**stubs**; ownership passes to WP2 and WP3 on merge)
- Create tests: `control-plane/tests/test_provider_settings.py`, `test_buildkit_registry_auth.py`, `test_backup_object_store_rendering.py`

- [ ] **Step 1: Change `config.py`.**
  - Add `KubernetesTarget = Literal["kind", "gke", "eks", "aks"]` and
    `MANAGED_KUBERNETES_TARGETS`.
  - Add every new field from the spec's "New settings" table, with the
    defaults given there.
  - Make `public_deployment_reasons` add
    `f"RUDDER_KUBERNETES_TARGET={target}"` for each managed target. The GKE
    string must stay the same.
  - Add the foreign-field rules for AWS and Azure fields. The broker URL is
    rejected only for `kind`, with the current message.
  - Replace the GKE body of `validate_kubernetes_target` with a lazy-import
    call to `providers.validate_target_settings(self)`.
- [ ] **Step 2: Move the GKE validation into `providers/gke.py`.** Move it
  verbatim as `validate_settings(settings)`. Factor the shared rules into
  `validate_managed_cluster(settings, target)` in `base.py`. Messages render
  with `target`, and the GKE output must be byte-identical. The existing
  `tests/test_gke_target.py` and `tests/test_gke_backup_settings.py` are the
  oracle.
- [ ] **Step 3: Write the stubs `providers/eks.py` and `providers/aks.py`.**
  Each has:
  - the class with its `ClassVar` capability flags from the spec;
  - every abstract method raising `NotImplementedError`;
  - `validate_settings` raising
    `ValueError("RUDDER_KUBERNETES_TARGET=eks is not available in this build yet.")`
    (and the `aks` equivalent);
  - a broker factory that raises the same message;
  - a header comment `# Stub owned by WP2 (EKS). Replace wholesale.` (or
    `WP3 (AKS)`).
- [ ] **Step 4: Finish the BuildKit path in `services/builder.py`.**
  - When `provider.image_builder == "buildkit"`, call
    `await provider.ensure_image_repository(repository)`.
  - If `creds := await provider.registry_credentials()`, write
    `{"auths": {host: {"auth": b64(user:password)}}}` to a `0700`
    `tempfile.mkdtemp()` directory, pass `DOCKER_CONFIG=<dir>` to the
    `buildctl` subprocess only, and delete the directory in `finally`. Add an
    optional `env` parameter to `_run` and `_stream`; the default `None` keeps
    today's behaviour.
  - Add `creds.password` to the `_scrub` token list.
  - If all `buildkit_tls_*` settings are set, add `--tlscacert`, `--tlscert`
    and `--tlskey`, and add `--tlsservername` when it is set.
  - If `provider.requires_immutable_digest`, pass
    `metadata_file=workdir / "buildkit-metadata.json"` and return
    `provider.validate_image_reference(f"{repository}@{digest}")`.
  - Kind must be unaffected: no credentials, no TLS, no metadata file, and the
    `repo:sha` result as before.
- [ ] **Step 5: Extend `runtime/kubernetes.py`.** Render
  `BackupObjectStore.pod_labels` as CNPG
  `spec.inheritedMetadata.labels`, and only when the mapping is non-empty.
  This keeps the GKE and Kind snapshots unchanged.
- [ ] **Step 6: Wire `providers/__init__.py` and `runtime/targets.py`.** The
  `eks` and `aks` arms import from the stub modules.
- [ ] **Step 7: Document the new variables in `.env.example`.** Add commented
  EKS and AKS blocks for every new variable, marked
  "Implemented, not verified".
- [ ] **Step 8: Write the tests.**
  - `test_provider_settings.py`:
    - `Settings.model_construct(kubernetes_target=t).is_public_deployment is
      True` and the reason string, for `t` in `gke`, `eks` and `aks`; `kind`
      stays `False`.
    - `Settings(kubernetes_target="eks")` and `"aks"` fail closed with the
      stub message.
    - Each foreign field is rejected on each wrong target.
    - The unsafe-default-secrets guard in `security.py` refuses an
      `eks`-constructed settings object that still has default secrets. Use
      `model_construct` so that validation stays out of the way.
  - `test_buildkit_registry_auth.py`: monkeypatch `builder.cloud_provider` to
    return a fake BuildKit provider that requires a digest. Fake `_stream` to
    capture `command` and `env`. Assert the `DOCKER_CONFIG` content and its
    mode, that the directory is removed afterwards, that the password is
    absent from the log store, the TLS flags, the `--metadata-file` flag, the
    digest result, and that `ensure_image_repository` is called before
    `buildctl`.
  - `test_backup_object_store_rendering.py`: drive `KubernetesRuntime` with
    hand-made `BackupObjectStore` values (EKS-like and AKS-like) and assert
    `destinationPath`, the merged credentials, annotations,
    `inheritedMetadata.labels`, `spec.env`, egress rules and the binder call
    order.
- [ ] **Step 9: Run the gates.** G-CP, G-UNCHANGED-TESTS and G-KIND.

**Acceptance:**
- Kind and GKE behave exactly as after 1A: the characterisation tests are
  untouched and still pass.
- `eks` and `aks` are accepted by the Literal but fail closed at startup.
- Every shared file that WP2 and WP3 would otherwise need is already final.

---

## WP2: EKS provider and contract tests (parallel)

**Files:** `control-plane/rudder_cp/runtime/providers/eks.py` (replace the
stub wholesale), `control-plane/rudder_cp/runtime/providers/aws_api.py`
(new), `control-plane/tests/test_eks_provider_{settings,target,images,backup,broker,registry}.py`,
`control-plane/tests/test_eks_sigv4.py`.

**No new dependencies.** Use raw `httpx`, in the same style as the GCP code.
Every network-touching function takes an optional `http: httpx.AsyncClient`
argument so that tests can inject `httpx.MockTransport`.

- [ ] **Step 1: Write SigV4 tests first, then `aws_api.py`.**
  - Credentials:
    `pod_identity_credentials(http)` reads `AWS_CONTAINER_CREDENTIALS_FULL_URI`
    and re-reads `AWS_CONTAINER_AUTHORIZATION_TOKEN_FILE` on every call,
    because the token rotates. It sends the token as the `Authorization`
    header and parses `AccessKeyId`, `SecretAccessKey`, `Token` and
    `Expiration`. Raise a clear `RuntimeError` if the variables are missing.
  - Signing: `sign_v4(...)` must pass the AWS published SigV4 test vectors
    (`get-vanilla`, `post-x-www-form-urlencoded`, and a session-token case).
    Copy the vectors into `test_eks_sigv4.py` with their source URL in a
    comment.
  - ECR (JSON 1.1, `X-Amz-Target AmazonEC2ContainerRegistry_V20150921.*`):
    `ecr_get_authorization_token(region)` decodes base64 `AWS:<token>`.
    `ecr_create_repository(region, name)` uses `imageTagMutability=MUTABLE`
    and `imageScanningConfiguration.scanOnPush=true`, and treats
    `RepositoryAlreadyExistsException` as success.
  - EKS (REST JSON): `eks_list_pod_identity_associations(cluster, namespace,
    service_account)` and `eks_create_pod_identity_association(cluster,
    namespace, service_account, role_arn)`.
- [ ] **Step 2: Write `EksProvider` in `eks.py`.** Class flags:
  `name="eks"`, `display_name="EKS"`, `image_builder="buildkit"`,
  `requires_immutable_digest=True`, `registry_insecure=False`.
  - `workload_placement()`: `{"rudder.pool": pool}`, plus the platform
    toleration only when `pool == "platform"`.
  - `certificate_issuer()`: the configured issuer.
  - `validate_image_reference()`: the ECR regex from the spec, the digest, and
    the `settings.registry` prefix. Message:
    `"EKS releases require an ECR immutable digest reference."`
  - `ensure_image_repository()`: strip the registry host and call
    `ecr_create_repository`.
  - `registry_credentials()`: call `ecr_get_authorization_token`.
  - `backup_store()`: only when `bucket and identity_ready and broker_url`.
    `display_name="S3"`, `destination_root=f"s3://{bucket}"`,
    `barman_credentials={"s3Credentials": {"inheritFromIAMRole": True}}`,
    `cluster_env={"AWS_REGION": aws_region}`, no annotations, egress
    `[(None, TCP53, UDP53), ("169.254.170.23/32", TCP80), (None, TCP443)]`,
    `requires_identity_binding=True`.
  - `backup_identity_binder()`: `HttpBackupIdentityBroker(broker_url)`.
  - `accounting_node_hostname()`: `"eks-runtime"`.
- [ ] **Step 3: Write `validate_settings(settings)` in `eks.py`.** Apply
  `validate_managed_cluster(settings, "eks")` plus every EKS rule in the spec's
  validation table, one clear message per rule.
- [ ] **Step 4: Write `EksBackupIdentityBroker` in `eks.py`.** It enforces the
  same namespace (`rudder-` prefix) and `dns_label` guards as
  `GkeBackupIdentityBroker`. It lists associations first:
  - the same role already associated: return;
  - a different role associated: raise `RuntimeError` (fail closed; never
    overwrite);
  - none: create one.

  Add a broker factory that reads the EKS broker variables from the spec.
- [ ] **Step 5: Write the tests.**

| File | Proves |
|---|---|
| `test_eks_provider_settings.py` | every validation rule, positive and negative; a full valid EKS `Settings` constructs; static S3 keys are rejected; BuildKit without mTLS is rejected; `is_public_deployment` |
| `test_eks_provider_target.py` | `cloud_provider()` returns `EksProvider`; `kubernetes_client` uses `from_in_cluster` (monkeypatched); placement for both pools; `runtime_settings()` fields |
| `test_eks_provider_images.py` | accepts a valid ECR digest; rejects a tag, another account or region, an Artifact Registry or ACR host, a missing prefix |
| `test_eks_provider_backup.py` | rendered CNPG Cluster, SA, egress NetworkPolicy and `AWS_REGION` env through `KubernetesRuntime` with fakes; nothing rendered when not ready |
| `test_eks_provider_registry.py` | `GetAuthorizationToken` and `CreateRepository` requests against `MockTransport`: target header, content type, signed `Authorization` shape, the session token header, the Pod Identity credential call with the token from a temp file; `AlreadyExists` is idempotent |
| `test_eks_provider_broker.py` | create, idempotent, conflicting-role and namespace-guard cases against `MockTransport`; the broker app accepts `RUDDER_KUBERNETES_TARGET=eks` |

- [ ] **Step 6: Run the gates.** G-CP and G-UNCHANGED-TESTS.

**Acceptance:**
- `Settings(kubernetes_target="eks", ...valid...)` constructs, and
  `cloud_provider()` returns a working `EksProvider`.
- Every interface member is covered by at least one test.
- No test opens a real socket.
- No file outside the WP2 ownership list changed.

---

## WP3: AKS provider and contract tests (parallel)

**Files:** `control-plane/rudder_cp/runtime/providers/aks.py` (replace the
stub wholesale), `control-plane/rudder_cp/runtime/providers/azure_api.py`
(new), `control-plane/tests/test_aks_provider_{settings,target,images,backup,broker,registry}.py`.

**No new dependencies.** Use raw `httpx` with injectable clients.

- [ ] **Step 1: Write `azure_api.py`.**
  - Token: `workload_identity_token(scope, http)` reads `AZURE_CLIENT_ID`,
    `AZURE_TENANT_ID`, `AZURE_AUTHORITY_HOST` and
    `AZURE_FEDERATED_TOKEN_FILE`; the AKS webhook injects these. It re-reads
    the token file on every call and POSTs
    `{authority}{tenant}/oauth2/v2.0/token` with
    `grant_type=client_credentials`,
    `client_assertion_type=urn:ietf:params:oauth:client-assertion-type:jwt-bearer`,
    `client_assertion=<file>` and `scope`.
  - ACR: `acr_refresh_token(registry_host, http)` exchanges the Entra token at
    `https://{registry_host}/oauth2/exchange`
    (`grant_type=access_token`, `service`, `tenant`, `access_token`). Before
    writing it, confirm the token audience required by the current ACR docs
    and record the source URL in a code comment.
  - ARM: `list_federated_credentials(...)` and `put_federated_credential(...)`
    on
    `management.azure.com/subscriptions/{sub}/resourceGroups/{rg}/providers/Microsoft.ManagedIdentity/userAssignedIdentities/{name}/federatedIdentityCredentials`.
    Pin a GA `api-version` and record it in a code comment.
- [ ] **Step 2: Write `AksProvider` in `aks.py`.** Use the same flags as EKS,
  with `name="aks"` and `display_name="AKS"`.
  - `validate_image_reference()`: the ACR regex, the digest and the prefix.
  - `ensure_image_repository()`: the default no-op.
  - `registry_credentials()`: user `00000000-0000-0000-0000-000000000000` with
    the ACR refresh token.
  - `backup_store()`: only when the account, container, client ID,
    `identity_ready` and the broker URL are all set. `display_name="Azure
    Blob"`, `destination_root=f"https://{account}.blob.core.windows.net/{container}"`,
    `barman_credentials={"azureCredentials": {"inheritFromAzureAD": True}}`,
    `service_account_annotations={"azure.workload.identity/client-id": client_id}`,
    `pod_labels={"azure.workload.identity/use": "true"}`, egress
    `[(None, TCP53, UDP53), (None, TCP443)]`,
    `requires_identity_binding=True`.
  - `accounting_node_hostname()`: `"aks-runtime"`.
- [ ] **Step 3: Write `validate_settings(settings)` in `aks.py`.** Apply
  `validate_managed_cluster(settings, "aks")` plus the AKS rules from the
  spec.
- [ ] **Step 4: Write `AksBackupIdentityBroker` in `aks.py`.** It applies the
  same namespace and SA guards, then lists the FICs:
  - the subject already present: return;
  - 20 or more FICs: raise `RuntimeError("Azure backup identity capacity
    reached (20 federated credentials per managed identity).")`;
  - otherwise: `PUT` a FIC named `rudder-<sha256(ns/sa)[:16]>` with the issuer
    from `RUDDER_AZURE_AKS_OIDC_ISSUER_URL`, the subject
    `system:serviceaccount:<ns>:<sa>` and the audience
    `["api://AzureADTokenExchange"]`.

  Add a broker factory that reads the AKS broker variables from the spec.
- [ ] **Step 5: Write the tests.** Use the same file matrix as WP2, with the
  `test_aks_provider_` prefix. AKS-specific assertions:
  - the `inheritedMetadata.labels` workload-identity label on the rendered
    Cluster;
  - the client-ID annotation on the SA and the `serviceAccountTemplate`;
  - the token request form fields;
  - the ACR exchange form;
  - the FIC `PUT` body;
  - the 20-FIC fail-closed case;
  - the idempotent existing subject.
- [ ] **Step 6: Run the gates.** G-CP and G-UNCHANGED-TESTS.

**Acceptance:** the same as WP2, with AKS in place of EKS.

---

## WP4a: AWS foundation, platform overlays and leftovers (parallel)

**Files:** `infra/aws/**`, `scripts/aws-leftovers.sh`, `docs/eks-operations.md`,
`control-plane/tests/test_aws_infra_{terraform,platform,scripts,leftovers}.py`.

Mirror `infra/gcp/terraform` file by file, as the spec's Terraform layout and
variable table describe. Read every `infra/gcp/terraform/*.tf` file first and
carry its comments' intent across.

- [ ] **Step 1: Write `versions.tf` and `providers.tf`.**
  `required_version >= 1.8.0`, `hashicorp/aws` pinned with `~>` to the current
  major, and `backend "s3" {}`. Do not set `use_lockfile` in the file; the
  owner passes it at `init`, because CI runs Terraform 1.9.8. In
  `providers.tf`, set `default_tags` (`platform = "rudder"`,
  `managed-by = "terraform"`).
- [ ] **Step 2: Write `variables.tf`.** Use every name in the spec's shared
  variable table, with the same validations as GCP: `dns_name` must end with a
  dot, and `backup_retention_days >= 7`. `deletion_protection` defaults to
  `true`. `dns_name` and `api_authorized_cidrs` have no defaults.
- [ ] **Step 3: Write `network.tf`.** A VPC; private and public subnets across
  2-3 AZs; the subnet tags `kubernetes.io/role/elb` and
  `kubernetes.io/role/internal-elb`; an IGW; **one** NAT gateway, with a
  comment on the cost trade-off.
- [ ] **Step 4: Write `cluster.tf`.**
  - `aws_eks_cluster` with `access_config.authentication_mode = "API"`,
    `bootstrap_cluster_creator_admin_permissions = false`, private and public
    endpoints with `public_access_cidrs = var.api_authorized_cidrs`,
    `upgrade_policy.support_type = "STANDARD"`, and
    `enabled_cluster_log_types = ["api", "audit"]`, which depends on a
    7-day-retention log group.
  - `deletion_protection = var.deletion_protection`. First check that the
    pinned provider exposes the argument; if it does not, document the
    fallback from the spec in a comment.
  - Access entries for `var.cluster_admin_principal_arns`.
  - A launch template with IMDSv2 required and hop limit 1, so Pods cannot use
    node credentials (the equivalent of GKE's `GKE_METADATA`).
  - Node groups `system`, `platform` (taint `rudder.pool=platform`,
    `NO_SCHEDULE`) and `workloads` (`count = var.enable_workloads_pool ? 1 :
    0`), with the labels and sizes from the spec.
  - Add-ons: `vpc-cni` with `enableNetworkPolicy = "true"`, `coredns`,
    `kube-proxy`, `eks-pod-identity-agent`, and `aws-ebs-csi-driver` with a
    Pod Identity association.
- [ ] **Step 5: Write `registry.tf`, `storage.tf` and `dns.tf`.**
  - ECR: `rudder/control-plane` repository (`IMMUTABLE`, `force_delete =
    false`) and the registry scanning configuration.
  - S3 backups bucket: versioning; public-access block; SSE-S3; a bucket
    policy that denies non-TLS access; noncurrent-version expiry after
    `backup_retention_days` on prefix `rudder/`; `force_destroy = false`.
  - Route 53 zone with `force_destroy = false`.
- [ ] **Step 6: Write `identity.tf`.**
  - The node role.
  - Pod Identity roles, trusted by `pods.eks.amazonaws.com` with
    `sts:AssumeRole` and `sts:TagSession`:
    - `runtime`: ECR `GetAuthorizationToken`, plus push, pull,
      `CreateRepository` and `DescribeRepositories` on `repository/rudder/*`;
    - `backup`: S3 `ListBucket` with the `rudder/${aws:PrincipalTag/kubernetes-namespace}/*`
      prefix condition, and object `Get`, `Put` and `Delete` on the same
      tag-scoped prefix;
    - `backup_identity_broker`: `eks:Create/List/DescribePodIdentityAssociation`
      on this cluster, and `iam:PassRole` on `backup` only, with the
      `iam:PassedToService` condition;
    - `cert_manager` and `external_dns`: Route 53, scoped to the zone;
    - `secret_sync`: `secretsmanager:GetSecretValue` and `DescribeSecret` on
      one secret;
    - `ebs_csi`.
  - `aws_eks_pod_identity_association` for each platform ServiceAccount. Use
    the names in `infra/kubernetes/platform/*.yaml`.
  - `aws_secretsmanager_secret.control_plane_runtime`, with no value and
    `recovery_window_in_days = 7`.
- [ ] **Step 7: Write `monitoring.tf` and `outputs.tf`.**
  `aws_budgets_budget`, monthly cost, with notifications at 50, 90 and 100 %
  to `alert_notification_emails`. The outputs give everything the bootstrap
  needs (cluster, registry, bucket, zone name servers, role ARNs, secret ARN).
  Also add `envs/production.tfvars.example` and `.gitignore` (copy GCP's).
- [ ] **Step 8: Generate the lock file.** Run
  `terraform -chdir=infra/aws/terraform init -backend=false` and then
  `terraform providers lock -platform=linux_amd64 -platform=linux_arm64 -platform=darwin_arm64`.
  Commit `.terraform.lock.hcl`.
- [ ] **Step 9: Write the scripts in `infra/aws/scripts/`.** Write them only;
  never run them.
  - `bootstrap-state.sh`: a versioned, encrypted, public-access-blocked state
    bucket; idempotent.
  - `preflight-eks.sh`: **read-only**. `aws sts get-caller-identity`, the
    vCPU quota for Running On-Demand Standard instances, and the cluster
    status and add-ons if the cluster exists. It requires
    `RUDDER_REQUIRED_EKS_VCPUS`.
  - `configure-kubectl.sh`: `aws eks update-kubeconfig`.
  - `bootstrap-platform.sh`: the same structure as the GCP script. It
    validates the required `RUDDER_*` variables, installs the pinned Helm
    charts, applies the portable `infra/kubernetes/platform` manifests plus the
    AWS overlays and `infra/kubernetes/buildkit`, and sets
    `RUDDER_KUBERNETES_API_SERVER_ENDPOINT_CIDR` to the control-plane subnet
    CIDRs, not a /32.
  - `verify-eks.sh`: read-only.
- [ ] **Step 10: Write the overlays in `infra/aws/kubernetes/`.**
  - `control-plane.yaml` with `RUDDER_KUBERNETES_TARGET=eks`, the pool
    `workloads`, the EKS variables, the `buildkit_tls_*` mounts and no GSA
    annotation;
  - `backup-identity-broker.yaml`;
  - `external-dns-values.yaml` (`provider.name: aws`, TXT owner
    `rudder-${RUDDER_EKS_CLUSTER}`, the same domain and label filters as GCP);
  - `cluster-issuer.yaml` (`route53` solver pinned to the hosted zone ID);
  - `secret-store.yaml` (External Secrets `aws` provider);
  - `storageclass.yaml` (gp3, EBS CSI).
- [ ] **Step 11: Write `scripts/aws-leftovers.sh`.** It follows the
  `gcp-leftovers.sh` contract exactly:
  - usage `scripts/aws-leftovers.sh REGION [--keep-bucket NAME]...`;
  - exit 0 when clean, 1 when billable resources are found, 2 on a usage,
    authentication or check error;
  - `AWS_PAGER=""`, never prompts;
  - only `describe-*`, `list-*` and `get-*` verbs.

  Sections: EKS clusters; EC2 instances that are not terminated; NAT gateways
  that are pending or available; Elastic IPs; ELBv2 and classic load
  balancers; EBS volumes and self-owned snapshots; interface VPC endpoints;
  ECR repositories; S3 buckets (global, respecting `--keep-bucket`); Route 53
  hosted zones (global); Secrets Manager secrets; CloudWatch log groups.
- [ ] **Step 12: Write `docs/eks-operations.md`.** Mirror
  `docs/gke-operations.md`: preflight, apply, bootstrap, verify, teardown and
  leftovers. Label it **Implemented, not verified** at the top. State the EKS
  control-plane charge in the first section. Explain that before destroy the
  operator must delete LoadBalancer Services and PVCs, otherwise the NLB and
  EBS volumes are orphaned.
- [ ] **Step 13: Write the tests.**
  - `test_aws_infra_terraform.py`: string-level contracts in the style of
    `test_gke_node_pool_scheduling_contract.py`. Check the pool labels and
    taints; that `system` is untainted; the IMDS hop limit of 1; the add-on
    list with network policy enabled; the Pod Identity trust and the
    `sts:TagSession`; the tag-scoped S3 prefix; the guards
    (`force_destroy = false` and friends); the budget; `STANDARD` support;
    that no `aws_iam_access_key` exists anywhere; and the backup lifecycle
    prefix `rudder/`.
  - `test_aws_infra_platform.py`: the overlays use target `eks`, the
    `workloads` pool, no `iam.gke.io` annotation and ExternalDNS provider
    `aws`.
  - `test_aws_infra_scripts.py`: `preflight-eks.sh` and `verify-eks.sh`
    contain no mutating verbs.
  - `test_aws_infra_leftovers.py`: a static allow-list of verbs. Then run the
    script with `PATH=<tmp fake bin>:/usr/bin:/bin`,
    `AWS_CONFIG_FILE=/dev/null` and `AWS_SHARED_CREDENTIALS_FILE=/dev/null`.
    The fake `aws` returns canned output per sub-command. Assert exit 0
    (clean), 1 (one NAT gateway), 1 (an unkept bucket), 0 (only the kept
    bucket), and 2 (the auth check fails).
- [ ] **Step 14: Run the gates.** G-TF-AWS, G-SH and G-CP.

**Acceptance:**
- Terraform validates without a backend.
- Every contract test passes.
- No command in any committed script mutates a cloud, except the clearly
  owner-run `bootstrap-state.sh`, `configure-kubectl.sh` and
  `bootstrap-platform.sh`, each of which has an owner-only header comment.
- The runbook never claims Verified.

---

## WP4b: Azure foundation, platform overlays and leftovers (parallel)

**Files:** `infra/azure/**`, `scripts/azure-leftovers.sh`,
`docs/aks-operations.md`,
`control-plane/tests/test_azure_infra_{terraform,platform,scripts,leftovers}.py`.

- [ ] **Step 1: Write `versions.tf` and `providers.tf`.** `hashicorp/azurerm`
  pinned with `~>` to the current major, and `backend "azurerm" {}`. In the
  provider, set `features.resource_group.prevent_deletion_if_contains_resources = true`,
  `storage_use_azuread = true` and `subscription_id = var.subscription_id`.
- [ ] **Step 2: Write `variables.tf`** from the spec's shared variable table,
  with the same validations as GCP.
- [ ] **Step 3: Write `network.tf`.** The resource group, the VNet and the
  node subnet. If `outbound_type == "userAssignedNATGateway"`, add an optional
  NAT gateway and public IP. The default is `loadBalancer`, for cost.
- [ ] **Step 4: Write `cluster.tf`.**
  - `azurerm_kubernetes_cluster` with `sku_tier = var.sku_tier` (default
    `Free`), `oidc_issuer_enabled = true`, `workload_identity_enabled = true`,
    and `network_profile` set to plugin `azure`, mode `overlay`, data plane
    `cilium` and policy `cilium`, with `pod_cidr = var.pods_cidr` and
    `service_cidr = var.services_cidr`.
  - `local_account_disabled = true`; Entra ID with `azure_rbac_enabled = true`;
    `api_server_access_profile.authorized_ip_ranges`; an automatic upgrade
    channel and a node OS upgrade channel.
  - The default pool is `system` (label `rudder.pool=system`, no taint, with
    `temporary_name_for_rotation`).
  - `azurerm_kubernetes_cluster_node_pool` resources `platform` (taint
    `rudder.pool=platform:NoSchedule`) and `workloads` (`count`).
  - `azurerm_management_lock` (`CanNotDelete`) on the cluster, with `count =
    var.deletion_protection ? 1 : 0`.
- [ ] **Step 5: Write `registry.tf`, `storage.tf` and `dns.tf`.**
  - ACR `Basic` with `admin_enabled = false`; AcrPull for the kubelet
    identity.
  - A StorageV2 LRS storage account with `shared_access_key_enabled = false`,
    `min_tls_version = "TLS1_2"`, no public nested items, versioning and
    blob delete retention.
  - Container `backups`, and a management policy that deletes versions older
    than `backup_retention_days` on prefix `backups/rudder/`.
  - A lock on the storage account (`count`).
  - `azurerm_dns_zone`, with no lock (see the spec).
- [ ] **Step 6: Write `identity.tf`.**
  - UAMIs `runtime`, `backup`, `backup_identity_broker`, `cert_manager`,
    `external_dns` and `secret_sync`.
  - Static FICs for every platform ServiceAccount, using the cluster OIDC
    issuer. The per-environment backup FICs are **not** in Terraform; the
    broker creates them.
  - Role assignments: AcrPush to `runtime`; Storage Blob Data Contributor
    scoped to the backups container for `backup`; a custom role with
    `federatedIdentityCredentials/read,write` scoped to the `backup` UAMI for
    `backup_identity_broker`; DNS Zone Contributor on the zone for
    `cert_manager` and `external_dns`; Key Vault Secrets User for
    `secret_sync`.
  - `azurerm_key_vault` with RBAC enabled, `soft_delete_retention_days = 7`
    and `purge_protection_enabled = false`, so a teardown can complete. State
    this choice in a comment.
- [ ] **Step 7: Write `monitoring.tf` and `outputs.tf`.**
  `azurerm_consumption_budget_subscription`, filtered to the Rudder resource
  group **and** the AKS node resource group (`MC_*`). A resource-group budget
  would miss the node VMs. Notifications at 50, 90 and 100 %. Add the outputs,
  `envs/production.tfvars.example` and `.gitignore`.
- [ ] **Step 8: Generate the lock file.** Run `init -backend=false` and
  `providers lock` for the same three platforms as WP4a. Commit the lock file.
- [ ] **Step 9: Write the scripts in `infra/azure/scripts/`.** Write them
  only; never run them.
  - `bootstrap-state.sh`;
  - `preflight-aks.sh`: read-only; `az account show`, and
    `az vm list-usage --location` against `RUDDER_REQUIRED_AKS_VCPUS`;
  - `configure-kubectl.sh`: `az aks get-credentials`, then
    `kubelogin convert-kubeconfig -l azurecli`;
  - `bootstrap-platform.sh`;
  - `verify-aks.sh`: read-only.
- [ ] **Step 10: Write the overlays in `infra/azure/kubernetes/`.** The same
  set as WP4a, using the Azure equivalents:
  - the `azure.workload.identity/client-id` annotation and the
    `azure.workload.identity/use` Pod label on platform Deployments;
  - ExternalDNS `azure` with workload identity;
  - cert-manager `azureDNS` with `managedIdentity.clientID`;
  - External Secrets `azurekv`;
  - the default StorageClass `managed-csi`.
- [ ] **Step 11: Write `scripts/azure-leftovers.sh`.** Usage
  `SUBSCRIPTION_ID [--keep-storage-account NAME]...`, with the same exit-code
  contract as the other leftovers scripts and only `list` and `show` verbs.
  Sections: AKS clusters; VMs and VM scale sets (AKS nodes are VMSS);
  managed disks and snapshots; public IPs; load balancers; NAT gateways;
  application gateways; ACR registries; storage accounts; DNS zones; key
  vaults, plus soft-deleted vaults as a note (they do not bill, but they block
  the name); Log Analytics workspaces; resource groups (the Rudder group and
  `MC_*` groups).
- [ ] **Step 12: Write `docs/aks-operations.md`.** Mirror the GKE runbook and
  label it **Implemented, not verified**. Cover the Free-tier control plane,
  the fact that ACR Basic bills daily even when idle, removing the locks
  through `deletion_protection=false` before destroy, and the 20-FIC backup
  ceiling.
- [ ] **Step 13: Write the tests.** The same four-file matrix as WP4a, with
  the `test_azure_infra_` prefix. Azure-specific assertions:
  - OIDC and workload identity are enabled;
  - the Cilium policy;
  - local accounts are disabled;
  - `shared_access_key_enabled = false`;
  - the locks are guarded by `count` and there is no lock on the DNS zone;
  - the budget is subscription-scoped and includes the node resource group;
  - no `client_secret` or storage key is output anywhere;
  - a fake `az` drives exit codes 0, 1 and 2.
- [ ] **Step 14: Run the gates.** G-TF-AZ, G-SH and G-CP.

**Acceptance:** the same as WP4a, for Azure.

---

## WP4c: Portable in-cluster BuildKit component (parallel)

**Files:** `infra/kubernetes/buildkit/{namespace,buildkitd,service,networkpolicy,certificates}.yaml`,
`control-plane/tests/test_buildkit_platform_contract.py`.

- [ ] **Step 1: Write `namespace.yaml`.** Namespace `rudder-build`, labelled
  `pod-security.kubernetes.io/enforce: privileged`, with a comment explaining
  why (rootless BuildKit needs unconfined seccomp and AppArmor). Label it
  `app.kubernetes.io/managed-by: rudder`.
- [ ] **Step 2: Write `buildkitd.yaml`.** One replica of
  `moby/buildkit:<version>-rootless@sha256:<digest>`. Pin the version and
  digest, and record the source URL.
  - Arguments: `--addr tcp://0.0.0.0:1234`, `--tlscacert`, `--tlscert`,
    `--tlskey` and `--oci-worker-no-process-sandbox`.
  - `runAsUser: 1000`, seccomp and AppArmor `Unconfined`.
  - `nodeSelector rudder.pool: ${RUDDER_BUILDKIT_POOL}`, default `workloads`,
    and no platform toleration.
  - `automountServiceAccountToken: false`, and **no** cloud-identity
    annotation or label.
  - Requests and limits, and an `emptyDir` cache with a size limit.
- [ ] **Step 3: Write `service.yaml` and `networkpolicy.yaml`.** A ClusterIP
  Service `buildkitd` on 1234. The NetworkPolicy admits ingress only from
  `rudder-system` Pods labelled as the control plane, on 1234. Egress allows
  DNS and TCP 80 and 443.
- [ ] **Step 4: Write `certificates.yaml`.** A cert-manager self-signed root,
  a CA `ClusterIssuer` `rudder-buildkit-ca`, a server `Certificate` in
  `rudder-build` (DNS
  `buildkitd.rudder-build.svc.cluster.local`), and a client `Certificate` in
  `rudder-system`. The control-plane overlays in WP4a and WP4b mount the
  client certificate.
- [ ] **Step 5: Write `test_buildkit_platform_contract.py`.** It asserts the
  digest-pinned rootless image, the mTLS arguments, the workloads-pool
  selector, the absence of `iam.gke.io`, `eks.amazonaws.com` and
  `azure.workload.identity` strings, the NetworkPolicy shape, and that the
  certificate DNS name equals the default `buildkit_addr` host used by the
  overlays.
- [ ] **Step 6 (optional, free): smoke test on a disposable local Kind
  cluster.** Label a Kind node `rudder.pool=workloads`, apply the component
  with cert-manager, and build one image to `kind-registry:5000` with
  `buildctl` and the client certificate. Record the result in the PR
  description. Do not commit Kind-specific changes.
- [ ] **Step 7: Run the gates.** G-CP and G-SH.

**Acceptance:** the manifests carry no cloud identity, are pinned by digest,
and pass the contract test.

---

## WP5: Integration and documentation sweep

**Files:** listed in the ownership table.

- [ ] **Step 1: Extend `.github/workflows/ci.yml`.** In the `infrastructure`
  job, add fmt, `init -backend=false` and `validate` steps for
  `infra/aws/terraform` and `infra/azure/terraform`, next to the existing GCP
  steps. The existing `bash -n` step already covers the new scripts.
- [ ] **Step 2: Add Make targets** `eks-preflight`, `eks-bootstrap`,
  `eks-verify`, `aks-preflight`, `aks-bootstrap` and `aks-verify`, mirroring
  the `gke-*` targets. Each has a `##` comment that says "owner-run; bills".
- [ ] **Step 3: Update `docs/multi-cloud.md`.**
  - Sections 5 and 6 change from "design only" to "**Implemented, not
    verified**", with the real mapping table from the spec.
  - Section 7 replaces the seven-interface diagram with the single
    `CloudProvider` interface and its members.
  - Add an explicit status table: Kind = Verified locally; GKE = Verified
    (Phase 4, pre-refactor) with contract tests after WP1 and live
    re-verification pending; EKS and AKS = Implemented, not verified.
- [ ] **Step 4: Update `docs/architecture.md`.**
  - The heading "Kubernetes path: Kind locally, GKE as the implemented cloud
    target" gains a provider table.
  - "GCP production topology" becomes "Cloud foundations", which names the
    three Terraform roots and attach mode.
  - "Deliberate boundaries" replaces "does not currently provision AWS or
    Azure" with an accurate statement: Rudder ships AWS and Azure foundations
    and providers (Implemented, not verified); an operator applies them;
    Rudder never provisions a cloud itself.
- [ ] **Step 5: Update `docs/index.md`.**
  - Update the "Planned / mapped" bullet and the status section.
  - Add `eks-operations.md` and `aks-operations.md` to "Project framing and
    setup" and "Operational references".
  - Add capability-finder rows for AWS and Azure and for the leftovers
    scripts.
  - Do **not** add links to `docs/superpowers/`; the index does not list
    specs or plans.
- [ ] **Step 6: Update `docs/configuration.md`** with every new setting and
  broker variable, by target.
- [ ] **Step 7: Sweep the remaining docs.** Search `README.md`,
  `docs/conclusion.md`, `docs/tech-stack.md` and `docs/overview.md` for
  `AWS|Azure|EKS|AKS|not implemented|design only` and correct each claim to
  the Implemented/Verified wording. Do not touch `PRODUCT.md` (see the
  ownership note above).
- [ ] **Step 8: Publish the runbooks to the wiki.** Add both runbooks to
  `docs/_Sidebar.md` and to `scripts/render-github-wiki.mjs` (follow
  `docs/wiki-publishing.md`).
- [ ] **Step 9: Run the gates.** G-CP, G-TF-GCP, G-TF-AWS, G-TF-AZ and G-SH.
  Also check that every relative link in the changed docs resolves.

**Acceptance:**
- No document calls AWS or Azure Verified.
- Every new runbook and setting is reachable from `docs/index.md` or
  `docs/configuration.md`.
- CI validates all three Terraform roots.

---

## Final step: owner-run paid sessions (never executed by an agent)

This section is a checklist for the repository owner. **Agents must not run
any command in it.** Run one cloud at a time and tear it down the same day.

**Cost warning:**
- **EKS bills about $0.10 per hour for the control plane from create to
  delete, even with zero nodes and zero workloads** (about $2.40 a day, or $73
  a month). On top of that come the NAT gateway (hourly plus per GB), the
  NLB, EC2 nodes, public IPv4 addresses (hourly each), EBS volumes and
  CloudWatch ingestion.
- **AKS** Free tier has no control-plane charge. Nodes, the Standard Load
  Balancer and public IPs, managed disks and **ACR Basic (billed per day even
  when idle)** do bill.
- Budgets alert; they do not cap spending.

### AWS (EKS)

```bash
# 0. Inputs: RUDDER_AWS_REGION, RUDDER_TF_STATE_BUCKET, envs/production.tfvars from the example.
bash infra/aws/scripts/bootstrap-state.sh                 # creates the versioned state bucket
make eks-preflight                                        # read-only: identity + vCPU quota
terraform -chdir=infra/aws/terraform init \
  -backend-config="bucket=${RUDDER_TF_STATE_BUCKET}" \
  -backend-config="key=rudder/production.tfstate" \
  -backend-config="region=${RUDDER_AWS_REGION}" \
  -backend-config="use_lockfile=true"
terraform -chdir=infra/aws/terraform plan -var-file=envs/production.tfvars -out=eks.tfplan
terraform -chdir=infra/aws/terraform apply eks.tfplan      # EKS control-plane billing starts here
bash infra/aws/scripts/configure-kubectl.sh
make eks-bootstrap
make eks-verify
# Acceptance: deploy the sample graph, then candidate failure, promotion and rollback; the
# multi-cloud.md §8 isolation probes; a CNPG base backup, WAL and restore drill; a TLS route.
# Record the results in docs/evidence/eks-<date>.md. Only then may docs say "Verified".

# Teardown (same day). The kubectl steps mirror docs/gke-operations.md, teardown steps 4-6.
kubectl delete ingress --all --all-namespaces --wait=true          # ExternalDNS removes its records
helm uninstall ingress-nginx --namespace ingress-nginx --wait      # releases the NLB
kubectl get services --all-namespaces --field-selector spec.type=LoadBalancer   # expect none
kubectl delete clusters.postgresql.cnpg.io --all --all-namespaces --wait=true
kubectl delete pvc --all --all-namespaces --wait=true              # releases EBS volumes
# Empty every object version in the backups bucket (or keep it: terraform state rm, then --keep-bucket).
terraform -chdir=infra/aws/terraform apply -var-file=envs/production.tfvars \
  -var deletion_protection=false -target=aws_eks_cluster.rudder
terraform -chdir=infra/aws/terraform plan -destroy -var-file=envs/production.tfvars \
  -var deletion_protection=false -out=eks-teardown.tfplan
terraform -chdir=infra/aws/terraform apply eks-teardown.tfplan
bash scripts/aws-leftovers.sh "$RUDDER_AWS_REGION" --keep-bucket "$RUDDER_TF_STATE_BUCKET"
# Exit 0 = clean. Exit 1 = something still bills: delete it and rerun. Exit 2 = the check is incomplete.
```

### Azure (AKS)

```bash
# 0. Inputs: RUDDER_AZURE_SUBSCRIPTION_ID, state storage account + container, envs/production.tfvars.
az login && az account set --subscription "$RUDDER_AZURE_SUBSCRIPTION_ID"
bash infra/azure/scripts/bootstrap-state.sh
make aks-preflight                                        # read-only: account + regional vCPU usage
terraform -chdir=infra/azure/terraform init \
  -backend-config="resource_group_name=${RUDDER_TF_STATE_RG}" \
  -backend-config="storage_account_name=${RUDDER_TF_STATE_ACCOUNT}" \
  -backend-config="container_name=tfstate" \
  -backend-config="key=rudder/production.tfstate" \
  -backend-config="use_azuread_auth=true"
terraform -chdir=infra/azure/terraform plan -var-file=envs/production.tfvars -out=aks.tfplan
terraform -chdir=infra/azure/terraform apply aks.tfplan
bash infra/azure/scripts/configure-kubectl.sh
make aks-bootstrap
make aks-verify
# The same acceptance matrix as EKS, recorded in docs/evidence/aks-<date>.md.

# Teardown (same day). The same kubectl sequence as EKS.
kubectl delete ingress --all --all-namespaces --wait=true
helm uninstall ingress-nginx --namespace ingress-nginx --wait      # releases the LB rule and public IP
kubectl delete clusters.postgresql.cnpg.io --all --all-namespaces --wait=true
kubectl delete pvc --all --all-namespaces --wait=true              # releases managed disks
terraform -chdir=infra/azure/terraform apply -var-file=envs/production.tfvars \
  -var deletion_protection=false \
  -target=azurerm_management_lock.cluster -target=azurerm_management_lock.storage
terraform -chdir=infra/azure/terraform plan -destroy -var-file=envs/production.tfvars \
  -var deletion_protection=false -out=aks-teardown.tfplan
terraform -chdir=infra/azure/terraform apply aks-teardown.tfplan
bash scripts/azure-leftovers.sh "$RUDDER_AZURE_SUBSCRIPTION_ID" \
  --keep-storage-account "$RUDDER_TF_STATE_ACCOUNT"
```

### GKE (regression after WP1)

At the next planned GKE resume, follow
[Pausing and resuming GKE](../../gke-operations.md#pausing-and-resuming-gke)
unchanged. Add one build, one deploy, one rollback and one backup to confirm
the refactored provider path. Then update the GKE status in
`docs/multi-cloud.md` from "live re-verification pending" to the new evidence
date.
