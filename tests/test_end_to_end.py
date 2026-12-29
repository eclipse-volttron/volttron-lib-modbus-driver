"""End to end in the master role: a real interface -> the real GeventProtocolProxyManager -> a real Modbus proxy
process -> the pymodbus simulator in modbus_simulator.py.

Needs only the installed packages and a free local port; no hardware. Skipped if pymodbus has no server support. The
tests share one simulator and one proxy for the module; every test that writes reverts on the way out.
"""
import pytest

pytest.importorskip('pymodbus.server')

from protocol_proxy.manager.gevent import GeventProtocolProxyManager
from volttrontesting.waiting import free_port

from volttron.driver.base.config import RemoteConfig
from volttron.driver.interfaces.modbus.config import ModbusPointConfig
from volttron.driver.interfaces.modbus.modbus import Modbus

from tests.e2e_support import Agent, start_simulator, stop

DEVICE = 'campus/b/rtu'
T = f'{DEVICE}/{{}}'.format

ROWS = [dict(volttron_point_name='ReturnAirCO2', address=1001, data_type='>f', units='PPM', writable=False),
        dict(volttron_point_name='Temp', address=1010, data_type='int16', units='F', writable=False),
        dict(volttron_point_name='CO2Stpt', address=1003, data_type='>f', units='PPM', writable=True, default_value='1000'),
        dict(volttron_point_name='Name', address=1005, data_type='string[6]', units='', writable=True),
        dict(volttron_point_name='padding', address=1008, data_type='pad[2]', units='', writable=False, table='holding'),
        dict(volttron_point_name='Mode', address=1010, data_type='uint16', units='', writable=True),
        dict(volttron_point_name='Missing', address=5000, data_type='uint16', units='', writable=True),   # illegal on the device
        dict(volttron_point_name='FanStatus', address=3, data_type='bool', units='', writable=False),
        dict(volttron_point_name='FanCmd', address=5, data_type='bool', units='', writable=True)]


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
def rtu(port):
    Modbus.default_config = {}
    iface = Modbus(RemoteConfig(driver_type='modbus', device_address='127.0.0.1', port=port, unit_id=1, timeout=15),
                   driver_agent=Agent())
    for row in ROWS:
        iface.insert_register(iface.create_register(ModbusPointConfig(**row)), DEVICE)
    iface.finalize_setup(initial_setup=True)
    return iface


@pytest.fixture
def reverted(rtu):
    """The interface, reverted after the test. Reading first records the clean values revert_all restores."""
    rtu.get_multiple_points(list(rtu.point_map))
    yield rtu
    rtu.revert_all()


def test_proxy_launched_and_device_registered(rtu):
    assert rtu.proxy_peer is not None and rtu.proxy_peer.socket_params is not None


def test_poll_decodes_every_table(rtu):
    results, _ = rtu.get_multiple_points(list(rtu.point_map))
    assert results[T('ReturnAirCO2')] == 412.5 and results[T('Temp')] == -7                  # input float and int
    assert results[T('CO2Stpt')] == 1000.0 and results[T('Name')] == 'RTU-7' and results[T('Mode')] == 3   # holding
    assert results[T('FanStatus')] is True and results[T('FanCmd')] is False                 # discrete input, coil


def test_poll_isolates_an_illegal_address_to_its_point(rtu):
    _, errors = rtu.get_multiple_points(list(rtu.point_map))
    assert list(errors) == [T('Missing')]


def test_poll_reads_a_pad_without_publishing_it(rtu):
    results, errors = rtu.get_multiple_points(list(rtu.point_map))
    assert T('padding') not in results and T('padding') not in errors
    assert len(results) == 7


def test_get_point(rtu):
    assert rtu.get_point(T('Mode')) == 3


def test_set_point(reverted):
    assert reverted.set_point(T('Mode'), '7') == 7          # a string, as vctl sends it; returns the requested value
    assert reverted.get_point(T('Mode')) == 7               # visible on the device


def test_set_multiple_points(reverted):
    written = {T('CO2Stpt'): 950.0, T('Name'): 'AHU-2', T('FanCmd'): True}
    assert reverted.set_multiple_points(list(written.items())) == (written, {})
    assert reverted.get_multiple_points(list(written))[0] == written          # visible on the device


def test_write_to_a_read_only_point_is_rejected(rtu):
    with pytest.raises(Exception, match='read only'):
        rtu.set_point(T('ReturnAirCO2'), 1)


def test_write_to_an_illegal_address_reports_an_error(rtu):
    with pytest.raises(Exception):
        rtu.set_point(T('Missing'), 1)


def test_revert_all(reverted):
    reverted.set_multiple_points([(T('CO2Stpt'), 950.0), (T('Mode'), 7), (T('Name'), 'AHU-2'), (T('FanCmd'), True)])
    reverted.revert_all()
    results, _ = reverted.get_multiple_points([T('CO2Stpt'), T('Mode'), T('Name'), T('FanCmd')])
    assert results[T('CO2Stpt')] == 1000.0                                                    # the default value
    assert (results[T('Mode')], results[T('Name')], results[T('FanCmd')]) == (3, 'RTU-7', False)   # the clean values
