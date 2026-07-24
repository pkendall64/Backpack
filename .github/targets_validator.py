import argparse
import configparser
import glob
import json
import os
import re
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

DEVICE_TYPES = ['txbp', 'vrx', 'timer', 'aat']
PLATFORMS = ['esp8285', 'esp32', 'esp32-c3', 'esp32-s3']
UPLOAD_METHODS = ['uart', 'etx', 'passthru', 'wifi']
DEVICE_KEYS = ['product_name', 'firmware', 'platform', 'upload_methods', 'validation_ignores']
BACKPACK_LAYOUT_KEYS = (
    'use_backpack',
    'debug_backpack_baud',
    'debug_backpack_rx',
    'debug_backpack_tx',
    'backpack_boot',
    'backpack_en',
)
UPSTREAM_TARGETS_REPO = os.environ.get('ELRS_TARGETS_REPO', 'https://github.com/ExpressLRS/targets.git')
UPSTREAM_TARGETS_REF = os.environ.get('ELRS_TARGETS_REF', 'master')
UPSTREAM_TX_VENDOR_ALIASES = {
    'hdzero-radio': 'hdzero',
    'radiosky': 'helloradio',
}
UPSTREAM_TX_TARGET_ALIASES = {
    'hdzero-radio.txbp.radio': ('hdzero', 'tx_2400', 'radio'),
    'jumper.txbp.t12-max': ('jumper', 'tx_2400', 't12'),
    'jumper.txbp.t15': ('jumper', 'tx_2400', 't-15'),
    'jumper.txbp.t20': ('jumper', 'tx_2400', 't-20'),
    'radiomaster.txbp.ax12': ('radiomaster', 'tx_dual', 'ax12'),
    'radiomaster.txbp.gx12': ('radiomaster', 'tx_dual', 'gx12'),
    'radiomaster.txbp.mt12': ('radiomaster', 'tx_2400', 'mt12'),
    'radiomaster.txbp.nomad': ('radiomaster', 'tx_dual', 'nomad'),
    'radiomaster.txbp.pocket': ('radiomaster', 'tx_2400', 'pocket'),
    'radiomaster.txbp.tx15': ('radiomaster', 'tx_dual', 'tx15'),
    'radiomaster.txbp.tx16mk3': ('radiomaster', 'tx_dual', 'tx16smk3'),
    'radiomaster.txbp.zorro': ('radiomaster', 'tx_2400', 'zorro'),
    'radiosky.txbp.v12': ('helloradio', 'tx_dual', 'v12'),
    'radiosky.txbp.v14': ('helloradio', 'tx_2400', 'v14'),
    'radiosky.txbp.v16': ('helloradio', 'tx_2400', 'v16'),
    'radiosky.txbp.v16r': ('helloradio', 'tx_2400', 'v16r'),
}
LOCAL_TX_EXCLUSIONS = {
    'generic.txbp.esp8285',
    'generic.txbp.esp32-c3',
}
UPSTREAM_TX_MISSING_VENDOR_EXCLUSIONS = {
    'diy',
    'generic',
}
UPSTREAM_TX_UPLOAD_METHOD_OVERRIDES = {
    'hdzero.tx_2400.radio': {'uart', 'wifi'},
}

# PlatformIO board -> targets.json "platform" value
BOARD_PLATFORMS = {
    'esp8285': 'esp8285',
    'esp12e': 'esp8285',
    'esp32dev': 'esp32',
    'esp32-c3-devkitm-1': 'esp32-c3',
    'esp32-s3-devkitc-1': 'esp32-s3',
}


@dataclass
class Finding:
    severity: str       # 'error' or 'warning'
    target: str         # 'vendor.type.device', or the offending vendor/environment
    code: str | None    # ignorable via the device's "validation_ignores" when set
    message: str


@dataclass(frozen=True)
class UpstreamTxTarget:
    vendor: str
    type: str
    device: str
    product_name: str
    upload_methods: tuple[str, ...]
    layout: dict

    @property
    def key(self):
        return (self.vendor, self.type, self.device)

    @property
    def label(self):
        return f'{self.vendor}.{self.type}.{self.device}'


def load_json_file(path: Path, label: str):
    try:
        with path.open() as f:
            return json.load(f)
    except FileNotFoundError as e:
        raise RuntimeError(f'{label} does not exist: {path}') from e
    except json.JSONDecodeError as e:
        raise RuntimeError(f'{label} is not valid JSON: {e}') from e


def load_environments():
    """Parse targets/*.ini and return {env_name: platform} for every [env:...] section,
    resolving each env's platform through its 'extends' chain down to an
    env_common_* section with a 'board'."""
    ini = configparser.RawConfigParser(strict=False)
    for inifile in sorted(glob.glob('targets/*.ini')):
        ini.read(inifile)

    def resolve_platform(section, seen=()):
        if section in seen or not ini.has_section(section):
            return None
        if ini.has_option(section, 'board'):
            return BOARD_PLATFORMS.get(ini.get(section, 'board'))
        if ini.has_option(section, 'extends'):
            for parent in re.split(r'[,\s]+', ini.get(section, 'extends')):
                platform = resolve_platform(parent, seen + (section,))
                if platform is not None:
                    return platform
        return None

    environments = {}
    for section in ini.sections():
        if section.startswith('env:'):
            environments[section[4:]] = resolve_platform(section)
    return environments


def clone_upstream_targets(repo_path: Path):
    try:
        subprocess.run(
            ['git', 'clone', '--quiet', '--depth', '1', '--branch', UPSTREAM_TARGETS_REF, UPSTREAM_TARGETS_REPO, str(repo_path)],
            check=True,
            capture_output=True,
            text=True,
        )
    except FileNotFoundError as e:
        raise RuntimeError('git is required to validate upstream TX targets') from e
    except subprocess.CalledProcessError as e:
        output = e.stderr.strip() or e.stdout.strip() or str(e)
        raise RuntimeError(f'failed to clone {UPSTREAM_TARGETS_REPO}@{UPSTREAM_TARGETS_REF}: {output}') from e


def has_backpack_layout(layout):
    return any(key in layout for key in BACKPACK_LAYOUT_KEYS)


def load_upstream_txbp_targets():
    with tempfile.TemporaryDirectory(prefix='elrs-targets-') as tempdir:
        repo_path = Path(tempdir) / 'targets'
        clone_upstream_targets(repo_path)
        upstream_targets = load_json_file(repo_path / 'targets.json', 'upstream targets.json')
        tx_targets = []

        for vendor, types in upstream_targets.items():
            for type, devices in types.items():
                if not type.startswith('tx_') or not isinstance(devices, dict):
                    continue
                for device, target in devices.items():
                    layout_file = target.get('layout_file')
                    if not isinstance(layout_file, str):
                        continue
                    layout = load_json_file(repo_path / 'TX' / layout_file, f'upstream TX layout "{layout_file}"')
                    merged_layout = dict(layout)
                    overlay = target.get('overlay')
                    if isinstance(overlay, dict):
                        merged_layout.update(overlay)
                    if not has_backpack_layout(merged_layout) or merged_layout.get('use_backpack') is not True:
                        continue
                    tx_targets.append(
                        UpstreamTxTarget(
                            vendor=vendor,
                            type=type,
                            device=device,
                            product_name=target.get('product_name', ''),
                            upload_methods=tuple(target.get('upload_methods', ())),
                            layout=merged_layout,
                        )
                    )
        return tx_targets


class TargetsValidator:
    def __init__(self, targets, environments, upstream_txbp_targets):
        self.targets = targets
        self.environments = environments
        self.findings = []
        self.ignores = {}  # target -> that device's "validation_ignores" set
        self.upstream_txbp_targets = upstream_txbp_targets
        self.upstream_txbp_targets_by_vendor = {}
        self.upstream_txbp_targets_by_key = {}

        for target in upstream_txbp_targets:
            self.upstream_txbp_targets_by_vendor.setdefault(target.vendor, []).append(target)
            self.upstream_txbp_targets_by_key[target.key] = target

    def error(self, target, message, code=None):
        self.findings.append(Finding('error', target, code, message))

    def warn(self, target, message, code=None):
        self.findings.append(Finding('warning', target, code, message))

    def validate(self):
        for vendor in self.targets:
            self.validate_vendor(vendor, self.targets[vendor])
        self.validate_unreferenced_environments()
        self.validate_upstream_txbp_targets()
        return self.findings

    def validate_vendor(self, vendor, types):
        if not re.match(r'^[a-z0-9_-]+$', vendor):
            self.error(vendor, f'vendor tag "{vendor}" can only include lowercase a-z, 0-9, and underscores and dashes')

        if 'name' not in types or not isinstance(types['name'], str) or not types['name']:
            self.error(vendor, f'vendor "{vendor}" must have a non-empty "name" child element')

        if not any(type in DEVICE_TYPES for type in types):
            self.error(vendor, f'vendor "{vendor}" must have at least one device type, one of {DEVICE_TYPES}')

        for type in types:
            if type not in DEVICE_TYPES + ['name']:
                self.error(vendor, f'invalid tag "{type}" in "{vendor}"')
            if type in DEVICE_TYPES:
                for device in types[type]:
                    self.validate_device(vendor, type, device, types[type][device])

    def validate_device(self, vendor, type, devname, device):
        target = f'{vendor}.{type}.{devname}'
        self.ignores[target] = set(device.get('validation_ignores', []))

        if not re.match(r'^[A-Za-z0-9_-]+$', devname):
            self.error(target, f'device tag "{devname}" can only include a-z, A-Z, 0-9, and underscores and dashes', 'invalid_device_tag')

        for key in device:
            if key not in DEVICE_KEYS:
                self.error(target, f'device "{target}" has an unknown child element "{key}"', 'unknown_device_key')

        if 'product_name' not in device or not isinstance(device['product_name'], str) or not device['product_name']:
            self.error(target, f'device "{target}" must have a non-empty "product_name" child element', 'missing_product_name')

        if 'upload_methods' not in device or not isinstance(device['upload_methods'], list) or not device['upload_methods']:
            self.error(target, f'device "{target}" must have a non-empty "upload_methods" list', 'missing_upload_methods')
        else:
            methods = device['upload_methods']
            for method in methods:
                if method not in UPLOAD_METHODS:
                    self.error(target, f'invalid upload method "{method}" for target "{target}", must be one of {UPLOAD_METHODS}', 'invalid_upload_method')
            if len(set(methods)) != len(methods):
                self.error(target, f'duplicate upload methods for target "{target}"', 'duplicate_upload_method')

        platform = device.get('platform')
        if platform not in PLATFORMS:
            self.error(target, f'device "{target}" must have a "platform" child element, one of {PLATFORMS}', 'invalid_platform')
            platform = None

        if 'firmware' not in device or not isinstance(device['firmware'], str):
            self.error(target, f'device "{target}" must have a "firmware" child element', 'missing_firmware')
        else:
            firmware = device['firmware']
            env_platform = self.environments.get(firmware + '_via_UART')
            if firmware + '_via_UART' not in self.environments:
                self.error(target, f'device "{target}" firmware "{firmware}" has no [env:{firmware}_via_UART] in targets/*.ini', 'invalid_firmware_file')
            elif env_platform is None:
                self.error(target, f'could not determine the platform of [env:{firmware}_via_UART] from targets/*.ini', 'unknown_env_platform')
            elif platform is not None and env_platform != platform:
                self.error(target, f'device "{target}" "firmware" and "platform" MUST match: firmware "{firmware}" is {env_platform}, not {platform}', 'firmware_platform_mismatch')

    def validate_unreferenced_environments(self):
        firmwares = set()
        for vendor in self.targets:
            for type in self.targets[vendor]:
                if type in DEVICE_TYPES:
                    for device in self.targets[vendor][type].values():
                        if isinstance(device.get('firmware'), str):
                            firmwares.add(device['firmware'])
        for env in sorted(self.environments):
            if not env.endswith('_via_UART'):
                continue
            firmware = env[:-len('_via_UART')]
            if firmware.startswith('DEBUG_'):
                continue
            if firmware not in firmwares:
                self.warn(env, f'[env:{env}] in targets/*.ini is not referenced by any target in hardware/targets.json')

    def validate_upstream_txbp_targets(self):
        matched_upstream_keys = set()

        for vendor, types in self.targets.items():
            devices = types.get('txbp')
            if not isinstance(devices, dict):
                continue

            for devname, device in devices.items():
                local_target = f'{vendor}.txbp.{devname}'
                if local_target in LOCAL_TX_EXCLUSIONS:
                    continue

                upstream_target = self.match_upstream_txbp_target(local_target, vendor, devname, device)
                if upstream_target is None:
                    self.warn(
                        local_target,
                        f'device "{local_target}" is not defined by any backpack-capable TX target in {UPSTREAM_TARGETS_REPO}@{UPSTREAM_TARGETS_REF}',
                        'extra_local_txbp_target',
                    )
                    continue

                matched_upstream_keys.add(upstream_target.key)
                self.validate_upstream_txbp_match(local_target, device, upstream_target)

        for upstream_target in sorted(self.upstream_txbp_targets, key=lambda target: target.key):
            if upstream_target.key in matched_upstream_keys or upstream_target.vendor in UPSTREAM_TX_MISSING_VENDOR_EXCLUSIONS:
                continue
            self.error(
                upstream_target.label,
                f'upstream TX target "{upstream_target.label}" ({upstream_target.product_name}) is missing from hardware/targets.json',
                'missing_local_txbp_target',
            )

    def match_upstream_txbp_target(self, local_target, vendor, devname, device):
        upstream_vendor = UPSTREAM_TX_VENDOR_ALIASES.get(vendor, vendor)
        candidates = self.upstream_txbp_targets_by_vendor.get(upstream_vendor, ())

        product_name = device.get('product_name')
        if isinstance(product_name, str):
            exact_name_matches = [target for target in candidates if target.product_name == product_name]
            if len(exact_name_matches) == 1:
                return exact_name_matches[0]

        alias = UPSTREAM_TX_TARGET_ALIASES.get(local_target)
        if alias is not None:
            return self.upstream_txbp_targets_by_key.get(alias)

        exact_device_matches = [target for target in candidates if target.device == devname]
        if len(exact_device_matches) == 1:
            return exact_device_matches[0]

        return None

    def validate_upstream_txbp_match(self, local_target, device, upstream_target):
        local_product_name = device.get('product_name')
        if local_product_name != upstream_target.product_name:
            self.warn(
                local_target,
                f'device "{local_target}" product_name "{local_product_name}" does not match upstream "{upstream_target.product_name}"',
                'upstream_product_name_mismatch',
            )

        local_methods = device.get('upload_methods')
        if not isinstance(local_methods, list) or not local_methods:
            return

        expected_methods = self.expected_upstream_txbp_upload_methods(upstream_target)
        local_method_set = set(local_methods)
        missing_methods = expected_methods - local_method_set
        if missing_methods:
            self.error(
                local_target,
                f'device "{local_target}" upload_methods {sorted(local_method_set)} must include {sorted(expected_methods)} for upstream TX target "{upstream_target.label}"',
                'txbp_upload_method_mismatch',
            )

        extra_methods = local_method_set - expected_methods
        if extra_methods:
            self.warn(
                local_target,
                f'device "{local_target}" upload_methods {sorted(local_method_set)} include extra methods {sorted(extra_methods)} beyond expected {sorted(expected_methods)} for upstream TX target "{upstream_target.label}"',
                'extra_txbp_upload_method',
            )

    def expected_upstream_txbp_upload_methods(self, upstream_target):
        override = UPSTREAM_TX_UPLOAD_METHOD_OVERRIDES.get(upstream_target.label)
        if override is not None:
            return set(override)

        expected_methods = {'wifi'}
        if all(key in upstream_target.layout for key in ('backpack_boot', 'backpack_en')):
            if upstream_target.layout.get('passthrough_baud') == 230400:
                expected_methods.add('passthru')
            else:
                expected_methods.add('etx')
        else:
            expected_methods.add('uart')
        return expected_methods

    @staticmethod
    def is_external_tx(upstream_target):
        serial_rx = upstream_target.layout.get('serial_rx')
        serial_tx = upstream_target.layout.get('serial_tx')
        return serial_rx is not None and serial_rx == serial_tx

    def report(self, warn_as_error=False):
        had_error = False
        for finding in self.findings:
            if finding.code is not None and finding.code in self.ignores.get(finding.target, ()):
                continue
            print(f'{finding.severity.upper()}: {finding.message}')
            if finding.severity == 'error' or warn_as_error:
                had_error = True
        return 1 if had_error else 0


def main():
    parser = argparse.ArgumentParser(description="Validate hardware/targets.json")
    parser.add_argument("--warn", "-w", action='store_true', default=False, help="Treat warnings as errors")
    args = parser.parse_args()

    try:
        targets = load_json_file(Path('hardware/targets.json'), 'hardware/targets.json')
    except RuntimeError as e:
        print(f'ERROR: {e}')
        return 1

    environments = load_environments()
    if not environments:
        print('ERROR: no [env:...] sections found in targets/*.ini, run from the repository root')
        return 1

    try:
        upstream_txbp_targets = load_upstream_txbp_targets()
    except RuntimeError as e:
        print(f'ERROR: {e}')
        return 1

    validator = TargetsValidator(targets, environments, upstream_txbp_targets)
    validator.validate()
    return validator.report(warn_as_error=args.warn)


if __name__ == '__main__':
    sys.exit(main())
