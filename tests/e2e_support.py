"""Stand-ins for the parts of the Platform Driver an interface talks to in the end-to-end tests, and the simulator
process. The interfaces under test are real and so are the proxy manager and the proxy processes they launch."""
import subprocess
import sys

from pathlib import Path

import gevent
import pytest

from volttrontesting.waiting import port_open, wait_for

SIMULATOR = Path(__file__).with_name('modbus_simulator.py')


class Core:
    spawn = staticmethod(gevent.spawn)


class Agent:
    """The driver agent of one interface: records what the interface pushes (served values, master writes)."""
    core = Core()
    equipment_model = None

    def __init__(self):
        self.pushed = []

    def publish_push(self, result):
        self.pushed.append(dict(result))

    def flat(self) -> dict:
        out = {}
        for values in self.pushed:
            out.update(values)
        return out


class Tree:
    """The equipment tree's memory of a served interface's values: what a re-registration after a proxy crash sends."""
    def __init__(self, values: dict):
        self.values = dict(values)

    def get_node(self, topic):
        if topic not in self.values:
            return None
        return type('Node', (), {'last_value': self.values[topic], 'last_updated': True})()


def start_simulator(port: int) -> subprocess.Popen:
    """The pymodbus simulator in modbus_simulator.py on 127.0.0.1:port, once it accepts connections."""
    process = subprocess.Popen([sys.executable, str(SIMULATOR), str(port)])
    if not wait_for(lambda: port_open('127.0.0.1', port, timeout=0.2), timeout=10):
        stop(process)
        pytest.fail(f'the Modbus simulator did not start on port {port}')
    return process


def stop(process: subprocess.Popen):
    process.terminate()
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()
