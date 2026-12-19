"""Run inside an isolated helper container; see this directory's README."""
import json
import os
from pathlib import Path
import re
import tempfile
import time
from urllib.request import build_opener, ProxyHandler, Request

from docker_updater import Docker, DockerError, MANAGED, Updater, create_spec

prefix = os.environ['GAPS_TEST_PREFIX']
assert prefix.startswith('gaps-updater-test-')
target, network, volume = prefix + '-app', prefix + '-net', prefix + '-data'
data_dir = Path('/managed-data')


class FixtureDocker(Docker):
    candidate = os.environ['GAPS_TEST_CANDIDATE']

    def pull(self, name):
        # Exercise replacement with local fixture images, never registry tags.
        pass

    def image(self, name):
        if name.startswith('primetime43/gaps-2:'):
            name = self.candidate
        return super().image(name)


docker = FixtureDocker()
docker.call('POST', '/networks/create', {'Name': network})
helper_id = docker.own_container()['Id']
docker.call('POST', f'/networks/{network}/connect', {'Container': helper_id})
try:
    docker.create(target, {
        'Image': prefix + '-old', 'Labels': {MANAGED: 'true'},
        'Env': ['GAPS_UPDATES_DIR=/control', 'CUSTOM_SETTING=kept'],
        'HostConfig': {'Binds': [volume + ':/app/data'], 'NetworkMode': network,
                       'PortBindings': {'4277/tcp': [{'HostIp': '0.0.0.0', 'HostPort': '0'}]}},
        'NetworkingConfig': {'EndpointsConfig': {network: {'Aliases': ['gaps-fixture']}}},
    })
    with tempfile.TemporaryDirectory() as folder:
        updater = Updater(docker, Path(folder) / 'control', Path(folder) / 'state', str(data_dir), target, 'primetime43/gaps-2')
        updater.wait_healthy()
        original = docker.container(target)
        updater.switch({'channel': 'develop'}, 'a' * 32)
        assert updater.status['state'] == 'done', updater.status
        current = docker.container(target)
        assert current['Image'] == docker.candidate
        assert 'CUSTOM_SETTING=kept' in current['Config']['Env']
        assert not any(value.startswith(('GAPS_BIND_ADDRESS=', 'GAPS_HTTP_PASSWORD='))
                       for value in current['Config']['Env']), current['Config']['Env']
        assert current['NetworkSettings']['Ports'] == original['NetworkSettings']['Ports'], 'Port changed'
        assert 'gaps-fixture' in current['NetworkSettings']['Networks'][network]['Aliases']
        url = 'http://gaps-fixture:4277'
        headers = {'Host': 'gaps-nas:4277'}
        opener = build_opener(ProxyHandler({}))
        with opener.open(Request(f'{url}/api/about', headers=headers), timeout=5) as response:
            assert json.load(response)['installType'] == 'docker'
        with opener.open(Request(f'{url}/api/preferences', headers=headers), timeout=5) as response:
            assert json.load(response)['language'] == 'fr'
        print('PASS: the candidate starts with legacy settings, preserves the LAN port, '
              'and serves requests addressed to the NAS hostname.', flush=True)
        with opener.open(Request(f'{url}/recommended', headers=headers), timeout=5) as response:
            main_script = re.search(rb'<script src="(main-[^"/]+\.js)"', response.read())
        assert main_script, 'Production index does not reference a fingerprinted entry script'
        asset = main_script[1].decode('ascii')
        with opener.open(Request(f'{url}/{asset}', headers={**headers, 'Accept-Encoding': 'gzip'}),
                         timeout=5) as response:
            assert response.headers['Content-Encoding'] == 'gzip', 'Production entry script must be compressed'
            assert 'Accept-Encoding' in response.headers['Vary'], 'Caches must distinguish encoded assets'
        print('PASS: the production image serves its compressed frontend bundle.', flush=True)

        docker.stop(target)
        docker.remove(target)
        docker.create(target, create_spec(original, original['Image']))
        updater.tick()
        assert updater.status['state'] == 'done', updater.status
        assert docker.container(target)['Image'] == current['Image']
        print('PASS: saved selection survives a Compose-style recreation.', flush=True)

        config_file = data_dir / 'config.enc'
        saved_config = config_file.read_bytes()
        docker.candidate = prefix + '-broken'

        def quick_health_check():
            for _ in range(8):
                if docker.healthy(target):
                    return
                time.sleep(0.5)
            raise DockerError('Fixture startup failed')

        updater.wait_healthy = quick_health_check
        updater.switch({'channel': 'stable'}, 'b' * 32)
        assert updater.status['state'] == 'error', updater.status
        assert 'previous build was restored' in updater.status['message'], updater.status
        assert docker.container(target)['Image'] == current['Image']
        assert config_file.read_bytes() == saved_config
        print('PASS: failed startup restores the previous image and configuration.', flush=True)
finally:
    if docker.container(target):
        docker.remove(target)
    docker.call('POST', f'/networks/{network}/disconnect', {'Container': helper_id})
    docker.call('DELETE', '/networks/' + network)
