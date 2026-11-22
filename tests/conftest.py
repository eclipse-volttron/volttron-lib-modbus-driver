"""Shared fixtures for the Modbus interface test suite. These run without a platform, a proxy, or a device."""
import csv

from pathlib import Path
from unittest import mock

import pytest

from volttron.driver.base.testing import FakePPM, build_interface, serialized      # noqa: F401  (re-exported for tests)
from volttron.driver.interfaces.modbus.modbus import Modbus, ModbusPointConfig


TESTS_DIR = Path(__file__).parent
CATALYST_CSV = TESTS_DIR.parent / 'modbus_example_registry.csv'
# A modbus_tk configuration: a two-column registry (Volttron Point Name, Register Name) completed from a register map.
MODBUSTK_REGISTRY_CSV = TESTS_DIR / 'modbustk_registry.csv'
MODBUSTK_MAP_CSV = TESTS_DIR / 'modbustk_map.csv'


def read_csv(path) -> list[dict]:
    with open(path, newline='') as f:
        return list(csv.DictReader(f))


def point(name, address, data_type='>f', writable=False, **extra):
    return ModbusPointConfig(volttron_point_name=name, address=address, data_type=data_type, writable=writable,
                             units=extra.pop('units', 'F'), **extra)


@pytest.fixture
def ppm():
    return FakePPM()


@pytest.fixture
def make_interface(ppm):
    """Build a real Modbus interface whose proxy manager is the FakePPM."""
    def build(points=(), base_topic='campus/building/rtu', **remote):
        remote = {'driver_type': 'modbus', 'device_address': '10.0.0.4', **remote}
        return build_interface(Modbus, remote, driver_agent=mock.Mock(equipment_model=None), ppm=ppm, points=points, base_topic=base_topic)
    return build


@pytest.fixture
def interface(make_interface):
    """Two floats at 1001 and 1003, a pad over 1005-1009, a uint16 at 1010, and two coils."""
    iface = make_interface([
        point('ReturnAirCO2', 1001),
        point('CO2Stpt', 1003, writable=True, default_value='1000'),
        point('gap', 1005, 'pad[5]', table='input'),
        point('Mode', 1010, 'uint16', writable=True),
        point('FanStatus', 3, 'bool'),
        point('FanCmd', 5, 'bool', writable=True),
    ])
    iface.proxy_peer = iface.ppm.peer
    return iface


TOPIC = 'campus/building/rtu/{}'.format


# ---------------------------------------------------------------------------- platform-level tests
# volttron-testing's pytest plugin provides the platform: ``platform_driver`` is the Platform Driver installed on the
# plugin's ``platform`` (one per test module), from its checkout when one is known (VOLTTRON_MODULAR_DRIVERS, an
# editable install, or this interface's place in the modular tree), otherwise from PyPI. The test modules choose
# their backends with ``pytest.mark.platform_backend``: ``testserver`` runs the driver in the test process with real
# protocol proxies, ``cli`` a real platform driven through vctl. Real-platform runs skip when
# VOLTTRON_TESTING_SKIP_PLATFORM is set or no platform with vctl driver can start here.
PLATFORM_DRIVER = 'platform.driver'


@pytest.fixture(scope='session')
def platform_cli_options():
    return dict(instance_name='modbus-driver-test')
