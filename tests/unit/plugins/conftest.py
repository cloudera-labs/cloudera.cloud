# -*- coding: utf-8 -*-

# Copyright 2026 Cloudera, Inc. All Rights Reserved.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Shared fixtures for Cloudera Data Warehouse (CDW) and Data Engineering (DE)
integration tests.

These are used by both the module_utils client tests (cdp_dw, cdp_de) and the
module tests (dw_secret_info, dw_connector, de) and therefore live in the common
ancestor conftest so they need not be duplicated per test file.
"""

from __future__ import absolute_import, division, print_function

__metaclass__ = type

import json
import os
import re
import time
import warnings

from typing import Callable, Generator
from urllib.error import HTTPError

import pytest

from ansible_collections.cloudera.cloud.plugins.module_utils.cdp_compute import (
    COMPUTE_CLUSTER_ACTIVE_STATUSES,
    COMPUTE_CLUSTER_CREATING_STATUSES,
    COMPUTE_CLUSTER_DELETED_STATUSES,
    CdpComputeClient,
    ComputeCluster,
)
from ansible_collections.cloudera.cloud.plugins.module_utils.cdp_de import (
    CDE_SERVICE_REMOVABLE_STATUSES,
    CDE_SERVICE_STOPPED_STATUSES,
    CDE_VC_REMOVABLE_STATUSES,
    CDE_VC_STOPPED_STATUSES,
    CDE_VC_TERMINATION_STATUSES,
    CdpDeClient,
    ServiceDescription,
    ServiceResources,
    VcDescription,
)
from ansible_collections.cloudera.cloud.plugins.module_utils.cdp_df import (
    CdpDfClient,
    DataFlowServiceDescription,
)
from ansible_collections.cloudera.cloud.plugins.module_utils.cdp_dw import (
    CdpDwClient,
    ClusterSummary,
    Connector,
    DW_CLUSTER_FAILED_STATUSES,
    DW_CLUSTER_RUNNING_STATUSES,
    DwSecret,
    VirtualWarehouse,
)
from ansible_collections.cloudera.cloud.plugins.module_utils.cdp_env import (
    CdpEnvClient,
    filter_subnets_by_expression,
)
from ansible_collections.cloudera.cloud.plugins.module_utils.cdp_ml import (
    CdpMlClient,
)
from ansible_collections.cloudera.cloud.tests.unit import (
    required_or_skip,
    CdpTestClient,
    HIVE_CONNECTOR_CONFIG,
    ICEBERG_CONNECTOR_CONFIG,
)


# Virtual Warehouse lifecycle helpers for integration tests
_VW_STABLE_STATES = frozenset({"Running", "Created", "Stopped"})
_VW_FAILED_STATES = frozenset({"Failed", "Error"})


# Session-scoped and self-contained (reads os.environ directly rather than via
# the function-scoped env_context) so the class-scoped existing_vw_* fixtures can
# depend on it. These do no network I/O; the value is the single shared client.
@pytest.fixture(scope="session")
def dw_client() -> CdpDwClient:
    """Provide a live Data Warehouse client, skipping when credentials are absent."""
    api_client = CdpTestClient(
        endpoint=required_or_skip("CDP_API_ENDPOINT"),
        access_key=required_or_skip("CDP_ACCESS_KEY_ID"),
        private_key=required_or_skip("CDP_PRIVATE_KEY"),
    )
    return CdpDwClient(api_client=api_client)


@pytest.fixture(scope="session")
def existing_dw_cluster_id() -> str:
    """Provide a valid DW cluster id from the environment."""
    return required_or_skip("CDW_CLUSTER_ID")


# TODO Refactor fixture to use future CDW Data Catalog API to discover a valid catalog ID from an existing DW cluster
@pytest.fixture(scope="session")
def existing_dw_dbc_id() -> str:
    """Provide a Database Catalog id for Virtual Warehouse tests.

    Virtual Warehouse creation is slow and costly, so these tests are gated on
    C(CDW_DBC_ID) being present in the environment.
    """
    return required_or_skip("CDW_DBC_ID")


##
# DW Cluster
##


_DW_INTTEST_NAME = "ansible-dw-inttest"


@pytest.fixture(scope="session")
def existing_dw_cluster(
    dw_client,
) -> Generator[ClusterSummary, None, None]:
    """Provide a DW ClusterSummary for read-only integration tests.

    Resolution strategy:
    1. If CDW_CLUSTER_ID is set, describe that cluster directly (no teardown).
    2. Elif CDP_ENVIRONMENT_NAME is set:
       a. Find a cluster named ``ansible-dw-inttest`` -> reuse (no teardown).
       b. No match -> create a minimal cluster, wait for Running, yield,
          teardown at session end.
    3. Neither set -> skip.
    """
    cluster_id = os.getenv("CDW_CLUSTER_ID")
    if cluster_id:
        cluster = dw_client.describe_cluster(cluster_id)
        if cluster is None:
            pytest.skip(f"CDW_CLUSTER_ID '{cluster_id}' not found")
        yield cluster
        return

    env_name = os.getenv("CDP_ENVIRONMENT_NAME")
    if not env_name:
        pytest.skip("CDW_CLUSTER_ID or CDP_ENVIRONMENT_NAME required")

    env_client = CdpEnvClient(api_client=dw_client.api_client)
    env_crn = env_client.get_environment_crn(env_name)
    if env_crn is None:
        pytest.skip(f"Environment '{env_name}' not found")

    # Query for a possible private cloud DW cluster with the inttest name
    existing = dw_client.get_cluster_by_name(_DW_INTTEST_NAME, env_crn=env_crn)
    if existing is not None:
        warnings.warn(
            f"DW cluster '{_DW_INTTEST_NAME}' already exists; "
            f"reusing {existing.id} without teardown",
        )
        yield existing
        return
    else:
        # Query for the singleton DW cluster for public cloud
        existing_clusters = dw_client.list_clusters(env_crn=env_crn)
        if existing_clusters:
            if len(existing_clusters) == 1:
                warnings.warn(
                    f"DW cluster '{existing_clusters[0].name}' already exists; "
                    f"reusing {existing_clusters[0].id} without teardown",
                )
                yield existing_clusters[0]
                return
            else:
                pytest.fail(
                    f"Multiple DW clusters exist in environment '{env_name}'; "
                    f"cannot auto-select",
                )

    try:
        created_id = _create_dw_cluster(dw_client, env_name)
    except Exception as e:
        pytest.fail(
            f"Could not auto-provision DW cluster in '{env_name}': {e}",
        )

    cluster = dw_client.wait_for_cluster_state(
        created_id,
        target_statuses=DW_CLUSTER_RUNNING_STATUSES,
    )

    try:
        yield cluster
    finally:
        try:
            dw_client.delete_cluster(created_id, force=True)
            dw_client.wait_for_cluster_state(
                created_id,
                target_statuses=set(),
            )
        except Exception as e:
            pytest.fail(
                f"Failed to delete auto-provisioned DW cluster {created_id}: {e}",
            )


@pytest.fixture
def cleanup_dw_cluster(
    dw_client,
) -> Generator[Callable[[str], None], None, None]:
    """Register DW cluster IDs for force-delete at teardown.

    Call the returned function with a cluster ID to schedule it for cleanup
    regardless of test outcome. Mirrors the C(cleanup_de_service) pattern.
    """
    cluster_ids = []

    def register(cluster_id):
        cluster_ids.append(cluster_id)

    try:
        yield register
    finally:
        for cluster_id in cluster_ids:
            existing = dw_client.describe_cluster(cluster_id)
            if existing is None:
                continue
            try:
                dw_client.delete_cluster(cluster_id, force=True)
                dw_client.wait_for_cluster_state(
                    cluster_id=cluster_id,
                    target_statuses=set(),
                )
            except Exception as e:
                warnings.warn(
                    f"cleanup_dw_cluster: failed to delete '{cluster_id}': {e}",
                )


def _create_dw_cluster(
    dw_client: CdpDwClient,
    env_name: str,
) -> str:
    """Create a DW cluster, auto-detecting platform. Returns the cluster ID."""
    env_client = CdpEnvClient(api_client=dw_client.api_client)
    env_crn = env_client.get_environment_crn(env_name)
    if env_crn is None:
        pytest.skip(f"Environment '{env_name}' not found")

    platform = os.getenv("CDW_CLUSTER_CLOUD_PLATFORM", "auto")

    if platform == "auto":
        env = env_client.describe_environment(env_name)
        if env is None:
            pytest.skip(f"Could not describe environment '{env_name}'")
        platform = env.get("cloudPlatform", "PRIVATE")

    if platform == "AWS":
        lb_subnets = (
            os.getenv("CDW_AWS_LB_SUBNETS", "").split(",")
            if os.getenv("CDW_AWS_LB_SUBNETS")
            else None
        )
        worker_subnets = (
            os.getenv("CDW_AWS_WORKER_SUBNETS", "").split(",")
            if os.getenv("CDW_AWS_WORKER_SUBNETS")
            else None
        )
        cluster_id = dw_client.create_aws_cluster(
            env_crn=env_crn,
            lb_subnet_ids=lb_subnets,
            worker_subnet_ids=worker_subnets,
            use_overlay_network=True,
            use_public_worker_node=True,
        )
    elif platform == "AZURE":
        cluster_id = dw_client.create_azure_cluster(
            env_crn=env_crn,
            subnet_name=required_or_skip("CDW_AZURE_SUBNET_NAME"),
            user_assigned_managed_identity=required_or_skip(
                "CDW_AZURE_MANAGED_IDENTITY",
            ),
        )
    else:
        cluster_id = dw_client.create_private_cluster(env_crn=env_crn)

    return cluster_id


@pytest.fixture
def disposable_dw_cluster(
    dw_client,
) -> Generator[ClusterSummary, None, None]:
    """Create a throwaway DW cluster for a single test, cleaned up at teardown.

    Gated on CDP_ENVIRONMENT_NAME. Cloud platform is auto-detected from the
    environment unless CDW_CLUSTER_CLOUD_PLATFORM is set. DW cluster creation
    is slow (20-40 min) so use sparingly.
    """
    env_name = required_or_skip("CDP_ENVIRONMENT_NAME")
    cluster_id = _create_dw_cluster(dw_client, env_name)

    cluster = dw_client.wait_for_cluster_state(
        cluster_id,
        target_statuses=DW_CLUSTER_RUNNING_STATUSES,
    )

    try:
        yield cluster
    finally:
        try:
            dw_client.delete_cluster(cluster_id, force=True)
            dw_client.wait_for_cluster_state(
                cluster_id,
                target_statuses=set(),
            )
        except Exception as e:
            warnings.warn(
                f"Failed to delete test DW cluster {cluster_id}: {e}",
            )


##
# Virtual Warehouse
##


def _wait_vw_stable(
    client: CdpDwClient,
    cluster_id: str,
    vw_id: str,
) -> VirtualWarehouse:
    """Poll until the Virtual Warehouse reaches a stable state, or fail."""
    timeout = int(os.getenv("CDW_VW_TIMEOUT", "3600"))
    deadline = time.time() + timeout
    while time.time() < deadline:
        vw = client.get_vw_by_id(cluster_id, vw_id)
        status = vw.status if vw is not None else None
        if status in _VW_STABLE_STATES:
            return vw
        if status in _VW_FAILED_STATES:
            raise AssertionError(f"Virtual Warehouse {vw_id} failed: {status}")
        time.sleep(15)
    raise AssertionError(
        f"Timed out waiting for Virtual Warehouse {vw_id} to stabilize",
    )


def _wait_vw_absent(
    client: CdpDwClient,
    cluster_id: str,
    vw_id: str,
) -> None:
    """Poll until the Virtual Warehouse no longer exists, or fail."""
    timeout = int(os.getenv("CDW_VW_TIMEOUT", "3600"))
    deadline = time.time() + timeout
    while time.time() < deadline:
        if client.get_vw_by_id(cluster_id, vw_id) is None:
            return
        time.sleep(15)
    raise AssertionError(
        f"Timed out waiting for Virtual Warehouse {vw_id} to be deleted",
    )


def _create_vw(
    client: CdpDwClient,
    cluster_id: str,
    dbc_id: str,
    name: str,
    vw_type: str,
) -> VirtualWarehouse:
    """Create a Virtual Warehouse and return it once stable."""
    created = client.create_vw(
        cluster_id=cluster_id,
        dbc_id=dbc_id,
        vw_type=vw_type,
        name=name,
    )
    assert created is not None
    return _wait_vw_stable(client, cluster_id, created.id)


def _provision_vw(
    request,
    dw_client: CdpDwClient,
    cluster_id: str,
    dbc_id: str,
    vw_type: str,
) -> Generator[VirtualWarehouse, None, None]:
    """Create a class-scoped Virtual Warehouse of the given type, cleaned up after.

    Uses the session-scoped C(dw_client)/C(existing_dw_*) fixtures (class scope is
    narrower than session, so this is legal). The warehouse name embeds the type
    so distinct per-type fixtures within a class never collide.
    """
    slug = re.sub(r"[^a-z0-9]", "", request.node.name.lower())[:12]
    name = f"ansible-{vw_type}-{slug}"

    existing = dw_client.get_vw_by_name(cluster_id, name)
    if existing is not None:
        warnings.warn(
            f"Virtual Warehouse {name} already exists; skipping creation and using existing VW {existing.id}",
        )
        vw = existing
    else:
        vw = _create_vw(dw_client, cluster_id, dbc_id, name, vw_type)

    try:
        yield vw
    finally:
        try:
            dw_client.delete_vw(cluster_id, vw.id)
        except Exception as e:
            warnings.warn(
                f"Failed to delete test Virtual Warehouse {vw.id} during cleanup: {e}",
            )


@pytest.fixture(scope="class")
def existing_vw_trino(
    request,
    dw_client,
    existing_dw_cluster_id,
    existing_dw_dbc_id,
) -> Generator[VirtualWarehouse, None, None]:
    """Class-scoped Trino Virtual Warehouse, shared across the suite's read/update tests."""
    yield from _provision_vw(
        request,
        dw_client,
        existing_dw_cluster_id,
        existing_dw_dbc_id,
        "trino",
    )


@pytest.fixture(scope="class")
def existing_vw_hive(
    request,
    dw_client,
    existing_dw_cluster_id,
    existing_dw_dbc_id,
) -> Generator[VirtualWarehouse, None, None]:
    """Class-scoped Hive Virtual Warehouse, shared across the suite's read/update tests."""
    yield from _provision_vw(
        request,
        dw_client,
        existing_dw_cluster_id,
        existing_dw_dbc_id,
        "hive",
    )


@pytest.fixture(scope="class")
def existing_vw_impala(
    request,
    dw_client,
    existing_dw_cluster_id,
    existing_dw_dbc_id,
) -> Generator[VirtualWarehouse, None, None]:
    """Class-scoped Impala Virtual Warehouse, shared across the suite's read/update tests."""
    yield from _provision_vw(
        request,
        dw_client,
        existing_dw_cluster_id,
        existing_dw_dbc_id,
        "impala",
    )


@pytest.fixture
def disposable_vw(
    request,
    dw_client,
    existing_dw_cluster_id,
    existing_dw_dbc_id,
) -> Generator[Callable[[str], VirtualWarehouse], None, None]:
    """Return a factory that creates throwaway Virtual Warehouses for destructive tests.

    Unlike the shared class-scoped C(existing_vw_*) fixtures, each warehouse
    from this factory is owned by a single test (e.g. a delete test) so removing
    it has no side effects. Any warehouse the test did not delete is cleaned up
    at teardown.
    """
    created_ids = []

    def _make(vw_type="trino") -> VirtualWarehouse:
        slug = re.sub(r"[^a-z0-9]", "", request.node.name.lower())[:12]
        name = f"ansible-{vw_type}-{slug}"
        vw = _create_vw(
            dw_client,
            existing_dw_cluster_id,
            existing_dw_dbc_id,
            name,
            vw_type,
        )
        created_ids.append(vw.id)
        return vw

    try:
        yield _make
    finally:
        for vw_id in created_ids:
            try:
                existing = dw_client.get_vw_by_id(existing_dw_cluster_id, vw_id)
                if existing:
                    dw_client.delete_vw(existing_dw_cluster_id, vw_id)
            except Exception as e:
                warnings.warn(
                    f"Failed to delete test Virtual Warehouse {vw_id} during cleanup: {e}",
                )


##
# Virtual Warehouse Secret
##


@pytest.fixture
def disposable_dw_secret(
    dw_client,
    existing_dw_cluster_id,
) -> Generator[Callable[[str], None], None, None]:
    """Return a callable that registers secret names for deletion at teardown."""
    secret_names = []

    def _register(secret_name) -> None:
        secret_names.append(secret_name)

    yield _register

    for secret_name in secret_names:
        try:
            existing = dw_client.get_secret(existing_dw_cluster_id, secret_name)
            if existing:
                dw_client.delete_secret(existing_dw_cluster_id, secret_name)
        except Exception as e:
            warnings.warn(
                f"Failed to delete test secret {secret_name} during cleanup: {e}",
            )


@pytest.fixture
def existing_dw_secret_k8s(
    request,
    dw_client,
    existing_dw_cluster_id,
    disposable_dw_secret,
) -> Generator[DwSecret, None, None]:
    """Create a Kubernetes secret (gated by CDW_SECRET_VALUE) and clean it up after."""
    secret_value = os.getenv("CDW_SECRET_VALUE")
    if not secret_value:
        pytest.skip(
            "CDW_SECRET_VALUE not set; skipping Kubernetes secret creation test",
        )

    secret_name = re.sub(r"[^A-Za-z0-9]", "", request.node.name)
    secret = dw_client.create_secret(
        cluster_id=existing_dw_cluster_id,
        secret_name=secret_name,
        secret_value=secret_value,
    )

    assert isinstance(secret, DwSecret)
    disposable_dw_secret(secret_name)

    yield secret


@pytest.fixture
def existing_dw_secret_provider(
    request,
    dw_client,
    existing_dw_cluster_id,
    disposable_dw_secret,
) -> Generator[DwSecret, None, None]:
    """Register a cloud-provider vault secret (gated by CDW_SECRET_PROVIDER_KEY)."""
    provider_key = os.getenv("CDW_SECRET_PROVIDER_KEY")
    if not provider_key:
        pytest.skip(
            "CDW_SECRET_PROVIDER_KEY not set; skipping cloud provider registration test",
        )

    secret_name = re.sub(r"[^A-Za-z0-9]", "", request.node.name)
    secret = dw_client.register_secret(
        cluster_id=existing_dw_cluster_id,
        secret_name=secret_name,
        secret_provider_key=provider_key,
        azure_vault_name=os.getenv("CDW_SECRET_AZURE_VAULT_NAME"),
    )

    assert isinstance(secret, DwSecret)
    disposable_dw_secret(secret_name)

    yield secret


##
# Virtual Warehouse Connector
##


@pytest.fixture
def valid_connector_name(request):
    """Provide a unique connector name for each test, stripped to alphanumerics only."""
    return re.sub(r"[^A-Za-z0-9]", "", request.node.name)


@pytest.fixture
def existing_connector(
    test_cdp_client,
    env_context,
    valid_connector_name,
    cleanup_connector,
) -> Generator[Connector, None, None]:
    """Fixture that creates a test connector (Hive), yields it, and cleans it up after the test."""
    cluster_id = env_context.get("CDW_CLUSTER_ID")
    client = CdpDwClient(api_client=test_cdp_client)

    existing = client.get_connector_by_name(cluster_id, valid_connector_name)
    if existing is not None:
        warnings.warn(
            f"existing_connector: connector {valid_connector_name} already exists; destroying connector {existing.id}",
        )
        client.delete_connector(cluster_id, existing.id)

    connector = client.create_connector(
        cluster_id=cluster_id,
        name=valid_connector_name,
        template="hive",
        description="Ansible integration test connector",
        config=HIVE_CONNECTOR_CONFIG,
    )
    cleanup_connector(valid_connector_name)

    yield connector


@pytest.fixture
def cleanup_connector(
    test_cdp_client,
    existing_dw_cluster_id,
) -> Generator[Callable[[str], None], None, None]:
    """Fixture that registers connector names for cleanup after the test.

    Call the returned function with one or more connector names to schedule
    them for deletion in teardown, regardless of test outcome.
    """
    names = []

    def register(*connector_names):
        names.extend(connector_names)

    try:
        yield register
    finally:
        client = CdpDwClient(api_client=test_cdp_client)
        for name in names:
            existing = client.get_connector_by_name(existing_dw_cluster_id, name)
            if existing is not None:
                try:
                    client.delete_connector(existing_dw_cluster_id, existing.id)
                except Exception as exc:
                    warnings.warn(
                        f"cleanup_connector: failed to delete '{name}': {exc}",
                    )


@pytest.fixture
def disposable_connector(
    request,
    dw_client,
    existing_dw_cluster_id,
) -> Generator[Connector, None, None]:
    """Creates a test connector and ensures cleanup regardless of test outcome."""
    connector_name = re.sub(r"[^A-Za-z0-9]", "", request.node.name)
    connector_config = {
        **ICEBERG_CONNECTOR_CONFIG,
        "fs.cache.directories": "/data/trino/caches/" + connector_name,
    }

    connector = dw_client.create_connector(
        cluster_id=existing_dw_cluster_id,
        name=connector_name,
        template="iceberg",
        config=connector_config,
        description="Ansible integration test connector",
    )
    assert isinstance(connector, Connector)
    assert connector.id is not None

    yield connector

    # Cleanup — squelch any error in case test already deleted it
    try:
        dw_client.delete_connector(existing_dw_cluster_id, connector.id)
    except Exception as e:
        warnings.warn(
            f"Failed to delete test connector {connector.id} during cleanup: {e}",
        )


##
# Data Engineering (DE) Service
##


# Session-scoped and self-contained (reads os.environ via required_or_skip
# rather than the function-scoped env_context) so the narrower-scoped DE
# fixtures can depend on it. Does no network I/O; the value is the shared client.
@pytest.fixture(scope="session")
def de_client() -> CdpDeClient:
    """Provide a live Data Engineering client, skipping when credentials are absent."""
    api_client = CdpTestClient(
        endpoint=required_or_skip("CDP_API_ENDPOINT"),
        access_key=required_or_skip("CDP_ACCESS_KEY_ID"),
        private_key=required_or_skip("CDP_PRIVATE_KEY"),
    )
    return CdpDeClient(api_client=api_client)


@pytest.fixture(scope="session")
def existing_de_service(de_client) -> Generator[ServiceDescription, None, None]:
    """Provide a Data Engineering service for the session, provisioning if needed.

    If CDP_DE_SERVICE is set (a service name or cluster id), that existing
    service is described and returned as-is; it is never torn down. Otherwise a
    net-new, minimally-sized service is enabled in CDP_DE_ENVIRONMENT (using
    a single, non-spot instance), shared across the suite, and disabled at
    session teardown.

    Enabling a DE service is slow and costly, so the create path is gated on
    CDP_DE_ENVIRONMENT being present; instance sizing is overridable via
    CDP_DE_INSTANCE_TYPE.
    """
    override = os.getenv("CDP_DE_SERVICE")
    if override:
        service = de_client.get_service_by_name(override) or de_client.describe_service(
            override,
        )
        if service is None:
            pytest.skip(f"CDP_DE_SERVICE '{override}' not found")
        yield service
        return

    env_name = required_or_skip("CDP_DE_ENVIRONMENT")
    # subnets = required_or_skip("CDP_DE_SUBNETS").split(",")
    name = "ansible-de-inttest"

    # Reuse a name collision rather than clobber it, and do not tear it down
    # since this run did not create it.
    existing = de_client.get_service_by_name(name, env_name=env_name)
    if existing is not None:
        warnings.warn(
            f"DE service {name} already exists; reusing {existing.clusterId} without teardown",
        )
        yield existing
        return

    try:
        created = de_client.enable_service(
            name=name,
            env=env_name,
            instance_type=os.getenv("CDP_DE_INSTANCE_TYPE", "r5.2xlarge"),
            minimum_instances=1,
            maximum_instances=2,
            minimum_spot_instances=0,
            maximum_spot_instances=0,
            # subnets=subnets,
            enable_public_endpoint=True,
        )
        assert created is not None
        ready = de_client.wait_for_service_state(
            created.clusterId,
            CDE_SERVICE_REMOVABLE_STATUSES,
        )

        yield ready
    except HTTPError as e:
        response = e.fp.read().decode("utf-8") if e.fp else ""
        error_response = json.loads(response) if response else {}
        warnings.warn(
            f"Failed to enable test DE service: {e.code} {e.msg}; Code: {error_response.get('code')}, Msg: {error_response.get('message')}",
        )
    finally:
        try:
            # Initiate the disable from a removable state, then wait to stopped.
            de_client.disable_service(created.clusterId, force=True)
            de_client.wait_for_service_state(
                created.clusterId,
                CDE_SERVICE_STOPPED_STATUSES,
            )
        except Exception as e:
            warnings.warn(
                f"Failed to disable test DE service {created.clusterId} during cleanup: {e}",
            )


def _resource_int(value):
    """Coerce a DE resource count (string/None/NULLABLE) to int, or None."""
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


@pytest.fixture
def cleanup_de_service(
    de_client,
) -> Generator[Callable[[str], None], None, None]:
    """Register DE service cluster ids for disable/removal after the test.

    Call the returned function with one or more cluster ids to schedule them
    for teardown regardless of test outcome. Each is disabled (from a removable
    state) and waited to a stopped status; ids that no longer exist are skipped.
    """
    cluster_ids = []

    def register(cluster_id):
        cluster_ids.append(cluster_id)

    try:
        yield register
    finally:
        for cluster_id in cluster_ids:
            existing = de_client.describe_service(cluster_id)
            if existing is None:
                continue
            try:
                # Initiate the disable from a removable state, then wait to stopped.
                de_client.disable_service(cluster_id, force=True)
                de_client.wait_for_service_state(
                    cluster_id=cluster_id,
                    target_statuses=CDE_SERVICE_STOPPED_STATUSES,
                )
            except Exception as e:
                warnings.warn(
                    f"cleanup_de_service: failed to disable '{cluster_id}': {e}",
                )


@pytest.fixture
def disposable_de_service(
    request,
    de_client,
) -> Generator[ServiceDescription, None, None]:
    """Provision a net-new, minimally-sized DE service owned by a single test.

    Unlike the shared C(existing_de_service), this service is created for the
    test that requests it, so disabling it has no side effects. It is enabled in
    CDP_DE_ENVIRONMENT (single, non-spot instance; sizing overridable via
    CDP_DE_INSTANCE_TYPE) and, if the test did not already remove it, disabled at
    teardown.

    Enabling a DE service is slow and costly, so this is gated on
    CDP_DE_ENVIRONMENT being present.
    """
    env_name = required_or_skip("CDP_DE_ENVIRONMENT")
    name = "ansible-" + re.sub(r"[^a-z0-9]", "-", request.node.name.lower())

    existing = de_client.get_service_by_name(name)
    if existing is not None:
        warnings.warn(
            f"Test DE service {existing.clusterId} already exists; will reuse and then teardown.",
        )

        ready = de_client.wait_for_service_state(
            existing.clusterId,
            CDE_SERVICE_REMOVABLE_STATUSES,
        )
    else:
        created = de_client.enable_service(
            name=name,
            env=env_name,
            instance_type=os.getenv("CDP_DE_INSTANCE_TYPE", "r5.2xlarge"),
            minimum_instances=1,
            maximum_instances=2,
            minimum_spot_instances=0,
            maximum_spot_instances=0,
            enable_public_endpoint=True,
        )
        assert created is not None

        ready = de_client.wait_for_service_state(
            created.clusterId,
            CDE_SERVICE_REMOVABLE_STATUSES,
        )

    try:
        yield ready
    finally:
        if de_client.describe_service(ready.clusterId) is not None:
            try:
                # Initiate the disable from a removable state, then wait to stopped.
                de_client.disable_service(ready.clusterId, force=True)
                de_client.wait_for_service_state(
                    cluster_id=ready.clusterId,
                    target_statuses=CDE_SERVICE_STOPPED_STATUSES,
                )
            except Exception as e:
                warnings.warn(
                    f"Failed to disable test DE service {ready.clusterId} during cleanup: {e}",
                )


@pytest.fixture
def resettable_de_service(
    de_client,
    existing_de_service,
) -> Generator[ServiceDescription, None, None]:
    """Snapshot a DE service's reconcilable configuration, yield it, then restore it.

    Captures the service's instance counts (and whitelist/load balancer CIDRs)
    before the test mutates them, then updates the service back to those values
    at teardown and waits for it to settle. Use with C(existing_de_service) for
    update/reconcile tests so they leave the shared service as they found it.
    """
    service = existing_de_service
    cluster_id = service.clusterId

    resources = service.resources
    if not isinstance(resources, ServiceResources):
        resources = ServiceResources()

    original = {
        "minimum_instances": _resource_int(resources.min_instances),
        "maximum_instances": _resource_int(resources.max_instances),
        "minimum_spot_instances": _resource_int(resources.min_spot_instances),
        "maximum_spot_instances": _resource_int(resources.max_spot_instances),
    }

    whitelist = service.whitelistIps
    if isinstance(whitelist, str) and whitelist:
        original["whitelist_ips"] = [c.strip() for c in whitelist.split(",")]
    loadbalancer = service.loadbalancerAllowlist
    if isinstance(loadbalancer, str) and loadbalancer:
        original["loadbalancer_allowlist"] = [
            c.strip() for c in loadbalancer.split(",")
        ]

    yield service

    restore = {k: v for k, v in original.items() if v is not None}
    if not restore:
        return
    try:
        de_client.update_service(cluster_id=cluster_id, **restore)
        de_client.wait_for_service_state(
            cluster_id=cluster_id,
            target_statuses=CDE_SERVICE_REMOVABLE_STATUSES,
        )
    except Exception as e:
        warnings.warn(
            f"Failed to restore DE service {cluster_id} config during cleanup: {e}",
        )


@pytest.fixture
def cleanup_de_virtual_cluster(
    de_client,
) -> Generator[Callable[[str, str], None], None, None]:
    """Register (cluster_id, vc_id) pairs for delete/removal after the test.

    Call the returned function with a cluster id and virtual cluster id to
    schedule that Virtual Cluster for teardown regardless of test outcome. Each
    is deleted (from a removable state) and waited to a stopped status; ids
    that no longer exist are skipped.
    """
    vc_refs = []

    def register(cluster_id, vc_id):
        vc_refs.append((cluster_id, vc_id))

    try:
        yield register
    finally:
        for cluster_id, vc_id in vc_refs:
            existing = de_client.describe_virtual_cluster(cluster_id, vc_id)
            if existing is None:
                continue
            try:
                de_client.delete_virtual_cluster(cluster_id, vc_id)
                de_client.wait_for_vc_state(
                    cluster_id=cluster_id,
                    vc_id=vc_id,
                    target_statuses=CDE_VC_STOPPED_STATUSES,
                )
            except Exception as e:
                warnings.warn(
                    f"cleanup_de_virtual_cluster: failed to delete '{vc_id}': {e}",
                )


@pytest.fixture
def disposable_de_virtual_cluster(
    request,
    de_client,
    existing_de_service,
) -> Generator[VcDescription, None, None]:
    """Provision a net-new Virtual Cluster owned by a single test.

    Created in the shared C(existing_de_service), so only the Virtual Cluster
    itself is scoped to the requesting test; deleting it has no side effects on
    the underlying DE service. Sizing is overridable via CDP_DE_VC_CPU_REQUESTS
    and CDP_DE_VC_MEMORY_REQUESTS. If the test did not already remove it, the
    Virtual Cluster is deleted at teardown.
    """
    cluster_id = existing_de_service.clusterId

    name = "ansible-" + re.sub(r"[^a-z0-9]", "-", request.node.name.lower())[:20].strip(
        "-",
    )

    # CDE retains stopped records instead of removing them; treat as absent to prevent indefinite waits for CDE_VC_REMOVABLE_STATUSES.
    existing = de_client.get_virtual_cluster_by_name(cluster_id, name)
    if existing is not None and existing.status in CDE_VC_STOPPED_STATUSES:
        existing = None
    if existing is not None:
        warnings.warn(
            f"Test Virtual Cluster {existing.vcId} already exists; will reuse and then teardown.",
        )
        ready = de_client.wait_for_vc_state(
            cluster_id,
            existing.vcId,
            CDE_VC_REMOVABLE_STATUSES,
        )
    else:
        created = de_client.create_virtual_cluster(
            name=name,
            cluster_id=cluster_id,
            cpu_requests=os.getenv("CDP_DE_VC_CPU_REQUESTS", "20"),
            memory_requests=os.getenv("CDP_DE_VC_MEMORY_REQUESTS", "80Gi"),
            vc_tier="ALLP",
            spark_version=os.getenv("CDP_DE_VC_SPARK_VERSION", "SPARK3_5_4"),
        )
        assert created is not None

        ready = de_client.wait_for_vc_state(
            cluster_id,
            created.vcId,
            CDE_VC_REMOVABLE_STATUSES,
        )

    try:
        yield ready
    finally:
        cleanup = de_client.describe_virtual_cluster(cluster_id, ready.vcId)
        if (
            cleanup is not None
            and cleanup.status
            not in CDE_VC_STOPPED_STATUSES | CDE_VC_TERMINATION_STATUSES
        ):
            try:
                de_client.delete_virtual_cluster(cluster_id, ready.vcId)
                de_client.wait_for_vc_state(
                    cluster_id=cluster_id,
                    vc_id=ready.vcId,
                    target_statuses=CDE_VC_STOPPED_STATUSES,
                )
            except Exception as e:
                warnings.warn(
                    f"Failed to delete test Virtual Cluster {ready.vcId} during cleanup: {e}",
                )


##
# ML Workspace
##


_ML_INTTEST_NAME = "ansible-ml-inttest"


@pytest.fixture(scope="session")
def ml_client() -> CdpMlClient:
    """Provide a live ML client, skipping when credentials are absent."""
    api_client = CdpTestClient(
        endpoint=required_or_skip("CDP_API_ENDPOINT"),
        access_key=required_or_skip("CDP_ACCESS_KEY_ID"),
        private_key=required_or_skip("CDP_PRIVATE_KEY"),
    )
    return CdpMlClient(api_client=api_client)


def _create_ml_workspace(
    ml_client: CdpMlClient,
    env_name: str,
    workspace_name: str,
    **overrides,
) -> dict:
    """Create an ML workspace with a minimal k8s_request, wait for ready, and
    return the C(describeWorkspace) response."""
    create_params = {
        "workspace_name": workspace_name,
        "environment_name": env_name,
        "provision_k8s_request": {
            "environmentName": env_name,
            "instanceGroups": [
                {
                    "name": "cpu_settings",
                    "instanceCount": 1,
                    "instanceType": os.getenv("CDP_ML_INSTANCE_TYPE", "m5.2xlarge"),
                    "instanceTier": "ON_DEMAND",
                    "autoscaling": {
                        "minInstances": 0,
                        "maxInstances": 1,
                        "enabled": True,
                    },
                    "rootVolume": {"size": 300},
                },
            ],
        },
    }
    create_params.update(overrides)

    ml_client.create_workspace(**create_params)

    return ml_client.wait_for_workspace_state(
        environment=env_name,
        workspace_name=workspace_name,
        target_states=CdpMlClient.READY_STATES,
        delay=30,
        timeout=3600,
    )


def _delete_ml_workspace(
    ml_client: CdpMlClient,
    workspace_name: str,
    env_name: str,
) -> None:
    """Force-delete an ML workspace and wait for it to be gone."""
    ml_client.delete_workspace(
        force=True,
        workspace_name=workspace_name,
        environment_name=env_name,
        remove_storage=True,
    )
    ml_client.wait_for_workspace_state(
        environment=env_name,
        workspace_name=workspace_name,
        target_states=None,
        delay=30,
        timeout=3600,
    )


@pytest.fixture(scope="session")
def existing_ml_workspace(ml_client) -> Generator[dict, None, None]:
    """Provide an ML Workspace C(describeWorkspace) response for read-only integration tests.

    Resolution strategy:
    1. If CDP_ML_WORKSPACE_NAME is set, describe that workspace directly (no teardown).
    2. Elif CDP_ENVIRONMENT_NAME is set:
       a. Find a workspace named ``ansible-ml-inttest`` -> reuse (no teardown).
       b. No match -> create a minimal workspace, wait for ready, yield,
          teardown at session end.
    3. Neither set -> skip.
    """
    workspace_name = os.getenv("CDP_ML_WORKSPACE_NAME")
    env_name = os.getenv("CDP_ENVIRONMENT_NAME")

    if workspace_name:
        workspace = ml_client.describe_workspace(name=workspace_name, env=env_name)
        if not workspace or workspace.get("workspace") is None:
            pytest.skip(f"CDP_ML_WORKSPACE_NAME '{workspace_name}' not found")
        yield workspace
        return

    if not env_name:
        pytest.skip("CDP_ML_WORKSPACE_NAME or CDP_ENVIRONMENT_NAME required")

    listing = ml_client.list_workspaces(env=env_name)
    existing = None
    for ws in listing.get("workspaces", []):
        if ws.get("instanceName") == _ML_INTTEST_NAME:
            existing = ws
            break

    if existing is not None:
        warnings.warn(
            f"ML workspace '{_ML_INTTEST_NAME}' already exists; "
            f"reusing without teardown",
        )
        yield ml_client.describe_workspace(crn=existing["crn"])
        return

    try:
        created = _create_ml_workspace(ml_client, env_name, _ML_INTTEST_NAME)
    except Exception as e:
        pytest.fail(f"Could not auto-provision ML workspace in '{env_name}': {e}")

    try:
        yield created
    finally:
        try:
            _delete_ml_workspace(ml_client, _ML_INTTEST_NAME, env_name)
        except Exception as e:
            pytest.fail(
                f"Failed to delete auto-provisioned ML workspace {_ML_INTTEST_NAME}: {e}",
            )


@pytest.fixture
def cleanup_ml_workspace(
    ml_client,
) -> Generator[Callable[[str, str], None], None, None]:
    """Register (name, env) pairs for force-delete at teardown.

    Call the returned function with a workspace name and environment name to
    schedule it for cleanup regardless of test outcome. Mirrors
    C(cleanup_dw_cluster)/C(cleanup_de_service).
    """
    refs = []

    def register(name, env):
        refs.append((name, env))

    try:
        yield register
    finally:
        for name, env in refs:
            existing = ml_client.describe_workspace(name=name, env=env)
            if not existing or existing.get("workspace") is None:
                continue
            try:
                _delete_ml_workspace(ml_client, name, env)
            except Exception as e:
                warnings.warn(
                    f"cleanup_ml_workspace: failed to delete '{name}': {e}",
                )


@pytest.fixture
def disposable_ml_workspace(
    request,
    ml_client,
) -> Generator[dict, None, None]:
    """Create a throwaway ML workspace for a single test, cleaned up at teardown.

    Gated on CDP_ENVIRONMENT_NAME. ML workspace creation is slow (20-40 min)
    so use sparingly.
    """
    env_name = required_or_skip("CDP_ENVIRONMENT_NAME")
    workspace_name = "ansible-" + re.sub(
        r"[^a-z0-9]",
        "-",
        request.node.name.lower(),
    )[
        :40
    ].strip("-")

    created = _create_ml_workspace(ml_client, env_name, workspace_name)

    try:
        yield created
    finally:
        try:
            _delete_ml_workspace(ml_client, workspace_name, env_name)
        except Exception as e:
            warnings.warn(
                f"Failed to delete test ML workspace {workspace_name} during cleanup: {e}",
            )


##
# Compute (externalized compute clusters)
##


@pytest.fixture(scope="session")

def compute_client() -> CdpComputeClient:
    """Provide a live Compute client, skipping when credentials are absent."""
    api_client = CdpTestClient(
        endpoint=required_or_skip("CDP_API_ENDPOINT"),
        access_key=required_or_skip("CDP_ACCESS_KEY_ID"),
        private_key=required_or_skip("CDP_PRIVATE_KEY"),
    )
    return CdpComputeClient(api_client=api_client)


_COMPUTE_INTTEST_NAME = "ansible-compute-inttest"


def _create_compute_cluster(
    compute_client: CdpComputeClient,
    env_name: str,
    name: str,
    timeout: int = 5400,
    **overrides,
) -> ComputeCluster:
    """Create an externalized compute cluster, wait for RUNNING, and return it described.

    No network arguments are sent: the API defaults work for the test environment.
    """
    env_crn = CdpEnvClient(api_client=compute_client.api_client).get_environment_crn(
        env_name,
    )
    if env_crn is None:
        pytest.skip(f"Environment '{env_name}' not found")

    create_params = {
        "name": name,
        "environment": env_crn,
        "description": "ansible integration test",
        "tags": {"purpose": "ansible-inttest"},
    }
    create_params.update(overrides)

    created = compute_client.create_cluster(**create_params)

    return compute_client.wait_for_cluster_state(
        created.clusterCrn,
        COMPUTE_CLUSTER_ACTIVE_STATUSES,
        timeout=timeout,
    )


def _delete_compute_cluster(
    compute_client: CdpComputeClient,
    cluster_crn: str,
    timeout: int = 3600,
) -> None:
    """Delete a compute cluster and wait for DELETED. Raises on failure."""
    cluster = compute_client.describe_cluster(cluster_crn)
    if cluster is None or cluster.status in COMPUTE_CLUSTER_DELETED_STATUSES:
        return

    if cluster.status != "DELETING":
        compute_client.delete_cluster(cluster_crn)

    compute_client.wait_for_cluster_state(
        cluster_crn,
        COMPUTE_CLUSTER_DELETED_STATUSES,
        timeout=timeout,
    )


@pytest.fixture(scope="session")
def existing_compute_cluster(
    compute_client,
) -> Generator[ComputeCluster, None, None]:
    """Provide a RUNNING, externalized, non-default compute cluster for integration tests.

    Resolution strategy (gated on CDP_ENVIRONMENT_NAME, otherwise skip):
    1. A cluster named ``ansible-compute-inttest`` already exists in the
       environment -> reuse it (no teardown); wait if it is still creating,
       fail if it is in any other status than RUNNING.
    2. No match -> create one (~35 min), wait for RUNNING, yield, and delete it
       at session end (~15 min).
    """
    env_name = os.getenv("CDP_ENVIRONMENT_NAME")
    if not env_name:
        pytest.skip("CDP_ENVIRONMENT_NAME required")

    existing = compute_client.get_cluster_by_name_and_env(
        _COMPUTE_INTTEST_NAME,
        env_name,
    )

    if existing is not None:
        warnings.warn(
            f"Compute cluster '{_COMPUTE_INTTEST_NAME}' already exists; "
            f"reusing without teardown",
        )
        if existing.status in COMPUTE_CLUSTER_CREATING_STATUSES:
            try:
                cluster = compute_client.wait_for_cluster_state(
                    existing.clusterCrn,
                    COMPUTE_CLUSTER_ACTIVE_STATUSES,
                    timeout=5400,
                )
            except Exception as e:
                pytest.fail(
                    f"Existing compute cluster '{_COMPUTE_INTTEST_NAME}' did not reach "
                    f"RUNNING: {e}",
                )
        else:
            cluster = compute_client.describe_cluster(existing.clusterCrn)
        if cluster is None or cluster.status not in COMPUTE_CLUSTER_ACTIVE_STATUSES:
            status = cluster.status if cluster is not None else "not found"
            pytest.fail(
                f"Existing compute cluster '{_COMPUTE_INTTEST_NAME}' is not RUNNING "
                f"(status: {status}); delete it or wait for it to finish",
            )
        yield cluster
        return

    try:
        created = _create_compute_cluster(
            compute_client,
            env_name,
            _COMPUTE_INTTEST_NAME,
            timeout=5400,
        )
    except Exception as e:
        pytest.fail(f"Could not auto-provision compute cluster in '{env_name}': {e}")

    try:
        yield created
    finally:
        try:
            _delete_compute_cluster(compute_client, created.clusterCrn)
        except Exception as e:
            pytest.fail(
                f"Failed to delete auto-provisioned compute cluster "
                f"{_COMPUTE_INTTEST_NAME}: {e}",
            )


def _compute_cluster_cleanup(
    compute_client: CdpComputeClient,
) -> Generator[Callable[[str], None], None, None]:
    """Shared body of the cleanup_compute_cluster fixtures (warn-only on failure)."""
    crns = []

    def register(cluster_crn):
        crns.append(cluster_crn)

    try:
        yield register
    finally:
        for crn in crns:
            try:
                _delete_compute_cluster(compute_client, crn)
            except Exception as e:
                warnings.warn(
                    f"cleanup_compute_cluster: failed to delete '{crn}': {e}",
                )


@pytest.fixture
def cleanup_compute_cluster(
    compute_client,
) -> Generator[Callable[[str], None], None, None]:
    """Register compute cluster CRNs for deletion at test teardown, whatever the outcome.

    Call the returned function with a cluster CRN as soon as it is known. Clusters
    that no longer exist or are already DELETED are skipped; failures only warn.
    """
    yield from _compute_cluster_cleanup(compute_client)


@pytest.fixture(scope="class")
def cleanup_compute_cluster_class(
    compute_client,
) -> Generator[Callable[[str], None], None, None]:
    """Like cleanup_compute_cluster, but deletes at the end of the test class.

    Use for ordered lifecycle classes whose tests share one cluster; the
    function-scoped fixture would delete it after the first test.
    """
    yield from _compute_cluster_cleanup(compute_client)

##
# Data Flow (DF) Service
##

def df_client(test_cdp_client) -> CdpDfClient:
    """Provide a live Data Flow client, skipping when credentials are absent."""
    return CdpDfClient(api_client=test_cdp_client)


def _disable_df_service(df_client: CdpDfClient, service_crn: str) -> None:
    """Disable a service and its deployments, waiting for NOT_ENABLED; no-op if already gone."""
    try:
        # get_service_by_crn() returns None once the service is NOT_ENABLED
        if df_client.get_service_by_crn(service_crn) is not None:
            df_client.wait_for_service_state(
                service_crn=service_crn,
                target_states=["NOT_ENABLED"],
                timeout=1800,  # 30 minutes
                delay=30,
                terminate_deployments=True,
            )
    except Exception as e:
        pytest.fail(f"Failed to clean up DataFlow service: {service_crn}. {e}")


def _provisioned_df_service(
    df_client: CdpDfClient,
    test_cdp_client,
    env_crn: str,
) -> Generator[DataFlowServiceDescription, None, None]:
    """Enable a service in env_crn, yield it once healthy, and disable it on exit.

    Fixtures delegate to this with ``yield from``.
    """
    subnets = CdpEnvClient(api_client=test_cdp_client).get_environment_subnets(env_crn)
    subnet_ids = filter_subnets_by_expression(subnets, "pub")

    enabled = df_client.enable_service(
        environment_crn=env_crn,
        min_k8s_node_count=3,
        max_k8s_node_count=10,
        use_public_load_balancer=True,
        private_cluster=False,
        cluster_subnet_ids=subnet_ids,
        load_balancer_subnet_ids=subnet_ids,
    )
    assert enabled is not None and enabled.crn
    service_crn = enabled.crn

    # try/finally so a failed wait still triggers cleanup of the half-enabled service
    try:
        service = df_client.wait_for_service_state(
            service_crn=service_crn,
            target_states=["GOOD_HEALTH"],
            timeout=3600,  # 60 minutes
            delay=30,
        )
        assert service is not None
        yield service
    finally:
        _disable_df_service(df_client, service_crn)


@pytest.fixture(scope="module")
def existing_df_service(
    df_client,
    test_cdp_client,
) -> Generator[DataFlowServiceDescription, None, None]:
    """Provide a Data Flow service for read-only tests, provisioning if needed.

    If ENV_CRN already has an enabled service, that service is returned as-is and
    never torn down. Otherwise a service is enabled in ENV_CRN, shared across the
    module, and disabled at module teardown.

    Module-scoped (not session) so a service this fixture created is released
    before other modules that enable their own service in the same environment.
    """
    env_crn = required_or_skip("ENV_CRN")

    existing = df_client.get_service_by_env_crn(env_crn)
    if existing is not None:
        yield existing
        return

    yield from _provisioned_df_service(df_client, test_cdp_client, env_crn)


@pytest.fixture
def deletable_df_service(
    df_client,
    test_cdp_client,
) -> Generator[DataFlowServiceDescription, None, None]:
    """Provision a healthy Data Flow service per test, for update/delete tests.

    Enabled through the client (not the module under test) and disabled on
    teardown unless the test already removed it.
    """
    env_crn = required_or_skip("ENV_CRN")

    yield from _provisioned_df_service(df_client, test_cdp_client, env_crn)


@pytest.fixture
def df_service_disable(df_client) -> Generator[Callable[[str], None], None, None]:
    """Register a service CRN a test enabled, to be disabled on teardown."""
    crns = []

    yield crns.append

    for service_crn in crns:
        _disable_df_service(df_client, service_crn)

