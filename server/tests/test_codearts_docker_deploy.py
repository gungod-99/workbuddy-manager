"""Both Fork deployment paths must start CA and preserve its private connection."""
from pathlib import Path

import pytest
import yaml


ROOT = Path(__file__).resolve().parents[2]


def compose(name):
    return yaml.safe_load((ROOT / name).read_text(encoding='utf-8'))


@pytest.mark.parametrize('name', ['docker-compose.yml', 'docker-compose.full.yml'])
def test_fork_compose_builds_manager_and_private_ca(name):
    config = compose(name)
    services = config['services']
    manager, ca = services['workbuddy-manager'], services['codearts2api']
    assert manager['build']['context'] == '.'
    assert manager['image'] == '${WB_MANAGER_IMAGE:-workbuddy-manager:latest}'
    assert ca['build'] == {'context': '.', 'dockerfile': 'deploy/codearts/Dockerfile'}
    assert manager['depends_on']['codearts2api']['condition'] == 'service_healthy'
    assert manager['environment']['WB_CODEARTS_BASE'] == ca['environment']['WB_CA_MANAGER_BASE']
    assert manager['environment']['WB_CODEARTS_CONNECTION_FILE'] == '/run/codearts-connection/connection.json'
    assert 'codearts-connection:/run/codearts-connection:ro' in manager['volumes']
    assert 'codearts-connection:/connection' in ca['volumes']
    assert 'codearts-data:/data' in ca['volumes']
    assert {'codearts-connection', 'codearts-data'} <= config['volumes'].keys()
    assert 'ports' not in ca
    assert not any('docker.sock' in item for item in manager['volumes'])


@pytest.mark.parametrize('name', ['docker-compose.yml', 'docker-compose.full.yml'])
def test_manager_identity_can_read_ca_credentials_and_keeps_permission_entrypoint(name):
    manager = compose(name)['services']['workbuddy-manager']
    # The CA bootstrap creates the connection file as 0600 under UID 10001.
    # Automatic UID detection from a bind mount would prevent Manager startup.
    assert str(manager['environment']['PUID']) == '10001'
    assert str(manager['environment']['PGID']) == '10001'
    ca_dockerfile = (ROOT / 'deploy/codearts/Dockerfile').read_text(encoding='utf-8')
    assert 'USER 10001:10001' in ca_dockerfile
    assert 'entrypoint' not in manager
    assert 'user' not in manager


@pytest.mark.parametrize('name', ['docker-compose.yml', 'docker-compose.full.yml'])
def test_fork_compose_keeps_port_timeouts_and_update_repository(name):
    manager = compose(name)['services']['workbuddy-manager']
    environment = manager['environment']
    assert manager['ports'] == ['${WB_BIND_HOST:-127.0.0.1}:${WB_HTTP_PORT:-7864}:7864']
    assert environment['WB_UPSTREAM_TIMEOUT'] == '${WB_UPSTREAM_TIMEOUT:-120}'
    assert environment['WB_CODEARTS_TIMEOUT'] == '${WB_CODEARTS_TIMEOUT:-600}'
    assert environment['WB_STREAM_IDLE_TIMEOUT'] == '${WB_STREAM_IDLE_TIMEOUT:-}'
    assert environment['WB_MANAGER_REPO'] == 'gungod-99/workbuddy-manager'
    assert environment['WB_ADMIN_PASSWORD'] == '${WB_ADMIN_PASSWORD:-}'


def test_full_compose_initializes_wb_before_starting_it_without_dependency_cycle():
    services = compose('docker-compose.full.yml')['services']
    manager, wb = services['workbuddy-manager'], services['workbuddy2api']
    assert set(services) == {'workbuddy-manager', 'workbuddy2api', 'codearts2api'}
    assert manager['environment']['WB2API_BASE'] == 'http://workbuddy2api:7863'
    assert manager['environment']['WB_DATA_DIR'] == '/opt/workbuddy/manager'
    assert manager['environment']['WB_AUTH_DIR'] == '/opt/workbuddy/workbuddy2api/auths'
    assert manager['environment']['WB_UPSTREAM_CONFIG'] == '/opt/workbuddy/workbuddy2api/config.json'
    assert '${WB_DATA_VOLUME:-./data}:/opt/workbuddy' in manager['volumes']
    assert wb['volumes'] == ['${WB_DATA_VOLUME:-./data}/workbuddy2api:/conf']
    assert wb['entrypoint'] == ['/app/wb2api', '-config', '/conf/config.json']
    assert wb['working_dir'] == '/conf'
    assert 'ports' not in wb
    assert wb['depends_on']['workbuddy-manager']['condition'] == 'service_healthy'
    assert wb['build'] == {'context': '.', 'dockerfile': 'deploy/wb/Dockerfile'}
    assert wb['image'] == '${WB_SCOPED_UPSTREAM_IMAGE:-workbuddy2api:wb-ca}'
    # Manager only imports compatible task scripts/config from the official image;
    # the running WB service must be built with this branch's signed-scope patch.
    assert manager['build']['args']['UPSTREAM_IMAGE'] == '${WB_UPSTREAM_IMAGE:-ghcr.io/ithtelab/workbuddy2api:latest}'
    assert 'workbuddy2api' not in manager['depends_on']
    assert not services['codearts2api'].get('depends_on')
