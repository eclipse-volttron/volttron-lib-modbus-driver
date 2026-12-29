"""End to end in the slave role: one real proxy process serves a Modbus unit for an interface in the slave role, and a
second interface in the master role reaches it through the same proxy, with a proxy crash in between. Over TLS the
served unit requires the master's certificate.

Each transport gets its own proxy; the tests of one transport share it and run in this file's order.
"""
import datetime
import ipaddress

import pytest

pytest.importorskip('pymodbus.server')

from protocol_proxy.manager.gevent import GeventProtocolProxyManager
from volttrontesting.waiting import free_port, wait_for

from volttron.driver.base.config import RemoteConfig
from volttron.driver.interfaces.modbus.config import ModbusPointConfig
from volttron.driver.interfaces.modbus.modbus import Modbus

from tests.e2e_support import Agent, Tree

S = 'campus/b/served/{}'.format
M = 'campus/b/master/{}'.format

SERVED_ROWS = [dict(volttron_point_name='ReturnAirCO2', address=1001, data_type='>f', units='PPM', default_value='412.5'),      # input
               dict(volttron_point_name='CO2Stpt', address=1003, data_type='>f', units='PPM', remote_writable=True, default_value='1000'),
               dict(volttron_point_name='Name', address=1005, data_type='string[6]', units='', table='holding', remote_writable=False, default_value='Rtu-1'),
               dict(volttron_point_name='Mode', address=1010, data_type='uint16', units='', remote_writable=True, default_value='3'),
               dict(volttron_point_name='FanStatus', address=3, data_type='bool', units='', default_value='TRUE'),                # discrete input
               dict(volttron_point_name='FanCmd', address=5, data_type='bool', units='', remote_writable=True, default_value='FALSE')]  # coil
MASTER_ROWS = [dict(volttron_point_name='ReturnAirCO2', address=1001, data_type='>f', units='PPM', writable=False),
               dict(volttron_point_name='CO2Stpt', address=1003, data_type='>f', units='PPM', writable=True),
               dict(volttron_point_name='Name', address=1005, data_type='string[6]', units='', writable=True),
               dict(volttron_point_name='Mode', address=1010, data_type='uint16', units='', writable=True),
               dict(volttron_point_name='FanStatus', address=3, data_type='bool', units='', writable=False),
               dict(volttron_point_name='FanCmd', address=5, data_type='bool', units='', writable=True)]
STARTING = {'ReturnAirCO2': 412.5, 'CO2Stpt': 1000.0, 'Name': 'Rtu-1', 'Mode': 3, 'FanStatus': True, 'FanCmd': False}


def make_certs(cert_dir):
    """A CA, a server certificate for 127.0.0.1 and a master certificate, all signed by the CA."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
    now = datetime.datetime.now(datetime.timezone.utc)
    before, after = now - datetime.timedelta(days=1), now + datetime.timedelta(days=1)

    def write(name, cert, key):
        (cert_dir / f'{name}.pem').write_bytes(cert.public_bytes(serialization.Encoding.PEM))
        (cert_dir / f'{name}.key').write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                                                 serialization.NoEncryption()))
        return str(cert_dir / f'{name}.pem'), str(cert_dir / f'{name}.key')
    ca_key = ec.generate_private_key(ec.SECP256R1())
    ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, 'modbus e2e CA')])
    ca = (x509.CertificateBuilder().subject_name(ca_name).issuer_name(ca_name).public_key(ca_key.public_key())
          .serial_number(x509.random_serial_number()).not_valid_before(before).not_valid_after(after)
          .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True).sign(ca_key, hashes.SHA256()))
    ca_path, _ = write('ca', ca, ca_key)

    def leaf(name, usage, san=None):
        key = ec.generate_private_key(ec.SECP256R1())
        builder = (x509.CertificateBuilder().subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)]))
                   .issuer_name(ca_name).public_key(key.public_key()).serial_number(x509.random_serial_number())
                   .not_valid_before(before).not_valid_after(after).add_extension(x509.ExtendedKeyUsage([usage]), critical=False))
        if san:
            builder = builder.add_extension(x509.SubjectAlternativeName(san), critical=False)
        return write(name, builder.sign(ca_key, hashes.SHA256()), key)
    server_cert, server_key = leaf('server', ExtendedKeyUsageOID.SERVER_AUTH, [x509.IPAddress(ipaddress.ip_address('127.0.0.1'))])
    master_cert, master_key = leaf('master', ExtendedKeyUsageOID.CLIENT_AUTH)
    return {'ca': ca_path, 'server_cert': server_cert, 'server_key': server_key, 'master_cert': master_cert, 'master_key': master_key}


@pytest.fixture(scope='module', params=['tcp', 'udp', 'tls'])
def transport(request):
    return request.param


@pytest.fixture(scope='module', autouse=True)
def fresh_proxy_managers(transport):
    """One proxy per transport: reset before and after each transport's tests."""
    GeventProtocolProxyManager.reset()
    yield
    GeventProtocolProxyManager.reset()


@pytest.fixture(scope='module')
def tls(transport, tmp_path_factory):
    """TLS settings for the served unit and for the master; empty for tcp and udp."""
    if transport != 'tls':
        return {}, {}
    certs = make_certs(tmp_path_factory.mktemp('modbus-tls'))
    return (dict(cert_path=certs['server_cert'], key_path=certs['server_key'], ca_path=certs['ca'], client_auth=True),
            dict(ca_path=certs['ca'], cert_path=certs['master_cert'], key_path=certs['master_key']))


@pytest.fixture(scope='module')
def port(transport):
    return free_port()


@pytest.fixture(scope='module')
def served(transport, tls, port):
    Modbus.default_config = {}
    iface = Modbus(RemoteConfig(driver_type='modbus', driver_role='slave', transport_protocol=transport, bind_host='127.0.0.1',
                                port=port, unit_id=7, **tls[0]), driver_agent=Agent())
    for row in iface.prepare_registry_config([dict(r) for r in SERVED_ROWS], iface.config):
        iface.insert_register(iface.create_register(ModbusPointConfig(**row)), 'campus/b/served')
    iface.finalize_setup(initial_setup=True)
    return iface


@pytest.fixture(scope='module')
def master(served, transport, tls, port):
    iface = Modbus(RemoteConfig(driver_type='modbus', transport_protocol=transport, device_address='127.0.0.1', port=port,
                                unit_id=7, timeout=5, **tls[1]), driver_agent=Agent())
    for row in MASTER_ROWS:
        iface.insert_register(iface.create_register(ModbusPointConfig(**row)), 'campus/b/master')
    iface.finalize_setup(initial_setup=True)
    return iface


def test_served_rows_default_to_data_source_server_and_writable(served):
    rows = served.prepare_registry_config([dict(r) for r in SERVED_ROWS], served.config)
    assert all(r['data_source'] == 'server' and r['writable'] is True for r in rows)


def test_unit_served_and_its_table_pushed_on_registration(served):
    assert served.proxy_peer is not None and served.proxy_peer.socket_params is not None
    assert wait_for(lambda: S('FanCmd') in served.driver_agent.flat())
    pushed = served.driver_agent.flat()
    assert (pushed[S('ReturnAirCO2')], pushed[S('Name')], pushed[S('FanStatus')]) == (412.5, 'Rtu-1', True)


def test_master_registers_with_the_same_proxy(served, master):
    assert master.proxy_peer is not None and master.proxy_peer is served.proxy_peer


def test_master_reads_the_starting_values(master):
    assert master.get_multiple_points(list(master.point_map)) == ({M(k): v for k, v in STARTING.items()}, {})


def test_platform_writes_served_values_inputs_included(served, master):
    served.driver_agent.pushed.clear()
    written = {S('ReturnAirCO2'): 450.25, S('FanStatus'): False, S('Mode'): 4}
    assert served.set_multiple_points(list(written.items())) == (written, {})
    assert served.driver_agent.flat() == written                         # reflected at once
    seen = {M('ReturnAirCO2'): 450.25, M('FanStatus'): False, M('Mode'): 4}
    assert master.get_multiple_points(list(seen))[0] == seen             # the master sees the platform write
    assert served.get_point(S('ReturnAirCO2')) == 450.25 and served.get_point(S('Mode')) == 4   # what the proxy holds


def test_master_writes_remote_writable_points(served, master):
    served.driver_agent.pushed.clear()
    written = {M('CO2Stpt'): 950.5, M('FanCmd'): True, M('Mode'): 5}
    assert master.set_multiple_points(list(written.items())) == (written, {})
    expected = {S('CO2Stpt'): 950.5, S('FanCmd'): True, S('Mode'): 5}
    assert wait_for(lambda: served.driver_agent.flat() == expected), served.driver_agent.flat()   # pushed to the served side
    assert served.get_multiple_points(list(expected))[0] == expected     # the served values hold the master write


def test_write_to_a_point_that_is_not_remote_writable_is_refused(master):
    results, errors = master.set_multiple_points([(M('Name'), 'Other')])
    assert results == {} and M('Name') in errors


def test_served_values_survive_a_proxy_crash_from_the_platform_memory(served, master):
    """The manager relaunches the proxy, both interfaces register again, and the served values come back from the
    tree values sent with the re-registration rather than from the starting values."""
    remembered = {'ReturnAirCO2': 450.25, 'CO2Stpt': 950.5, 'Mode': 5, 'FanCmd': True, 'FanStatus': False, 'Name': 'Rtu-1'}
    served.driver_agent.equipment_model = Tree({S(k): v for k, v in remembered.items()})
    try:
        old_peer = served.proxy_peer
        old_peer.process.terminate()
        assert wait_for(lambda: served.proxy_peer is not None and served.proxy_peer is not old_peer
                        and served.proxy_peer.socket_params is not None and master.proxy_peer is served.proxy_peer, 20)
        wait_for(lambda: master.get_multiple_points([M('Mode')])[0], 20)
        topics = [M('ReturnAirCO2'), M('CO2Stpt'), M('Mode'), M('FanCmd')]
        assert master.get_multiple_points(topics)[0] == {M(k): remembered[k] for k in ('ReturnAirCO2', 'CO2Stpt', 'Mode', 'FanCmd')}
    finally:
        served.driver_agent.equipment_model = None


def test_revert_all_restores_the_starting_values(served, master):
    served.set_multiple_points([(S('ReturnAirCO2'), 450.25), (S('Mode'), 4)])
    served.revert_all()
    topics = ['ReturnAirCO2', 'CO2Stpt', 'Mode', 'FanCmd']
    assert master.get_multiple_points([M(k) for k in topics])[0] == {M(k): STARTING[k] for k in topics}
