"""End to end through the Transform column: a real DriverAgent applies the transforms around a real interface, its
proxy and the pymodbus simulator in modbus_simulator.py.

A plain interface on the same device reads the raw registers. It is registered first: the meter's registration
replaces the register tables of that device on the proxy, and the plain interface's reads still go through.
"""
from types import SimpleNamespace
from unittest import mock

import pytest

pytest.importorskip('pymodbus.server')

from protocol_proxy.manager.gevent import GeventProtocolProxyManager
from volttrontesting.waiting import free_port

from volttron.driver.base.config import RemoteConfig
from volttron.driver.base.driver import DriverAgent
from volttron.driver.interfaces.modbus.config import ModbusPointConfig
from volttron.driver.interfaces.modbus.modbus import Modbus

from tests.e2e_support import Agent, Core, start_simulator, stop

D = 'campus/b/meter'
M = f'{D}/{{}}'.format

METER_ROWS = [
    dict(volttron_point_name='Temp', address=1010, data_type='int16', writable=False, transform='scale(0.1)'),
    dict(volttron_point_name='CO2', address=1001, data_type='>f', writable=False, transform='sunssf(Mode)'),   # Mode (3) stands in for a SunSpec factor
    dict(volttron_point_name='Mode', address=1010, data_type='uint16', writable=True),
    dict(volttron_point_name='Stpt', address=1003, data_type='>f', writable=True, transform='transform(scale(0.1), add(-40))'),
    dict(volttron_point_name='Unimpl', address=1010, data_type='int16', writable=False, transform='invalid(-7)'),  # the device reports the sentinel
    dict(volttron_point_name='Sum', data_source='virtual', transform='sum_of(Temp, Mode)', address=0, data_type='uint16')]


class Node(SimpleNamespace):
    @property
    def data_source(self):
        return self.config.data_source


class Tree:
    """The parts of the equipment tree the DriverAgent uses for transforms: nodes holding config and last_value."""
    def __init__(self):
        self.nodes = {}

    def add_points(self, device, configs):
        for c in configs:
            t = f'{device}/{c.volttron_point_name}'
            self.nodes[t] = Node(identifier=t, config=c, last_value=None, last_updated=None, is_point=True, meta_data={},
                                 active=True)

    def get_node(self, t):
        return self.nodes.get(t)

    def device_points(self, device):
        return [n for t, n in self.nodes.items() if t.rsplit('/', 1)[0] == device]

    def is_active(self, t):
        return True


@pytest.fixture(scope='module', autouse=True)
def fresh_proxy_managers():
    GeventProtocolProxyManager.reset()
    yield
    GeventProtocolProxyManager.reset()


@pytest.fixture(scope='module')
def port():
    process = start_simulator(port := free_port())
    yield port
    stop(process)


@pytest.fixture(scope='module')
def raw(port):
    """The holding register behind Stpt, read without a transform."""
    Modbus.default_config = {}
    iface = Modbus(RemoteConfig(driver_type='modbus', device_address='127.0.0.1', port=port, unit_id=1, timeout=15),
                   driver_agent=Agent())
    iface.insert_register(iface.create_register(ModbusPointConfig(volttron_point_name='CO2Stpt', address=1003,
                                                                  data_type='>f', writable=True)), 'campus/b/rtu')
    iface.finalize_setup(initial_setup=True)
    return iface


@pytest.fixture(scope='module')
def tree():
    return Tree()


@pytest.fixture(scope='module')
def meter(raw, port, tree):
    rows = [ModbusPointConfig(**r) for r in METER_ROWS]
    tree.add_points(D, rows)
    agent = DriverAgent(RemoteConfig(driver_type='modbus', device_address='127.0.0.1', port=port, unit_id=1, timeout=15),
                        core=Core(), equipment_model=tree, scalability_test=None, tz='UTC', unique_id='meter',
                        vip=mock.Mock())
    agent.add_registers(rows, D)
    return agent


@pytest.fixture(scope='module')
def poll(meter):
    return meter.get_multiple_points([M('Temp'), M('CO2'), M('Mode'), M('Unimpl')])


def test_derived_point_is_kept_from_the_interface(meter):
    assert M('Sum') not in meter.interface.point_map and meter.interface.proxy_peer is not None


def test_scale_on_a_decoded_int16(poll):
    assert poll[0][M('Temp')] == -0.7


def test_factor_from_the_same_poll(poll):
    assert poll[0][M('CO2')] == 412500.0


def test_sentinel_is_held_out_with_an_error(poll):
    results, errors = poll
    assert M('Unimpl') not in results and 'produced no value' in errors[M('Unimpl')]


def test_factor_from_last_value(meter, tree):
    tree.nodes[M('Mode')].last_value = 1
    assert meter.get_point(M('CO2')) == 4125.0


def test_derived_from_last_values(meter, tree):
    tree.nodes[M('Mode')].last_value = 1
    tree.nodes[M('Temp')].last_value = -0.7
    assert meter.get_point(M('Sum')) == pytest.approx(0.3, abs=1e-9)


def test_write_inverts_to_the_raw_register(meter, raw):
    assert meter.set_point(M('Stpt'), 10.0) == 10.0
    assert raw.get_point('campus/b/rtu/CO2Stpt') == 500.0
    assert meter.get_point(M('Stpt')) == 10.0                    # the engineering value read back
