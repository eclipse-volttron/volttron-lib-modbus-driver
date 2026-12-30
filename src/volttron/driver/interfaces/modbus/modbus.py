# -*- coding: utf-8 -*- {{{
# vim: set fenc=utf-8 ft=python sw=4 ts=4 sts=4 et:
#
# Copyright 2020, Battelle Memorial Institute.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
# http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
#
# This material was prepared as an account of work sponsored by an agency of
# the United States Government. Neither the United States Government nor the
# United States Department of Energy, nor Battelle, nor any of their
# employees, nor any jurisdiction or organization that has cooperated in the
# development of these materials, makes any warranty, express or
# implied, or assumes any legal liability or responsibility for the accuracy,
# completeness, or usefulness or any information, apparatus, product,
# software, or process disclosed, or represents that its use would not infringe
# privately owned rights. Reference herein to any specific commercial product,
# process, or service by trade name, trademark, manufacturer, or otherwise
# does not necessarily constitute or imply its endorsement, recommendation, or
# favoring by the United States Government or any agency thereof, or
# Battelle Memorial Institute. The views and opinions of authors expressed
# herein do not necessarily state or reflect those of the
# United States Government or any agency thereof.
#
# PACIFIC NORTHWEST NATIONAL LABORATORY operated by
# BATTELLE for the UNITED STATES DEPARTMENT OF ENERGY
# under Contract DE-AC05-76RL01830
# }}}
"""Modbus driver interface: a master reaching a device (``driver_role: master``, the default) or a Modbus TCP unit served
to a remote master (``driver_role: slave``).

All Modbus communication happens in the Modbus Protocol Proxy, a separate process shared by every Modbus device.
This interface declares each device's register data types to the proxy once, then reads and writes decoded values
by address. Grouping registers into requests, padding, and value encoding are the proxy's job; the exchange itself
(registration, reply parsing, batching, failure handling) is :class:`ProxyBackedInterface`.

In the slave role the registry rows are the served registers: ``set_point`` stores a value in any table (inputs are
the telemetry the unit serves) and reflects it into the equipment tree at once, ``get_multiple_points`` reports what
the proxy holds, and the master's accepted writes to ``Remote Writable`` points (coils and holding registers by
default) arrive as pushes. Served rows default to ``data_source: server``, so they are never polled.
"""
from gevent import monkey
monkey.patch_socket()

import logging

from collections import defaultdict
from typing import Any, cast

from protocol_proxy.protocol.modbus.registers import DATATYPE, PAD, RegisterSpec, is_boolean_spelling, parse_type_spec

from volttron.driver.base.config import DataSource
from volttron.driver.base.interfaces import BaseInterface, BaseRegister, BasicRevert
from volttron.driver.base.proxy_interface import PointError, ProxyBackedInterface

from .config import (ByteOrder, DriverRole, LEGACY_COLUMN_HINTS, ModbusPointConfig, ModbusRemoteConfig, ROLE_ALIASES,
                     Table, TransportProtocol, WriteMode, merge_register_map, normalize_register_map, register_name_of)

_log = logging.getLogger(__name__)
_POLLED_SOURCES = {'short_poll', 'long_poll', 'poll_once', 'shortpoll', 'longpoll', 'pollonce'}

PYTHON_TYPES = {DATATYPE.BITS: bool, DATATYPE.STRING: str, DATATYPE.FLOAT32: float, DATATYPE.FLOAT64: float}


class ModbusRegister(BaseRegister):
    """One point (or pad) on a Modbus device: where it lives and how the proxy should decode it. A ``bit`` register is
    one bit of a holding or input register, read from the word the proxy decodes and written with a mask write."""

    def __init__(self, point_name: str, units: str, read_only: bool, table: Table, spec: RegisterSpec,
                 description: str = '', default_value: Any = None, bit: int | None = None):
        # The base driver only distinguishes 'bit' from 'byte' to label booleans in publish metadata.
        super().__init__('bit' if table.is_bits else 'byte', read_only, point_name, units, description=description)
        self.table = table
        self.spec = spec
        self.bit = bit
        if table.is_bits or bit is not None or getattr(spec, 'boolean', False):
            self.python_type = bool
        else:
            self.python_type = PYTHON_TYPES.get(spec.data_type, int)
        self.default_value = default_value       # Value to revert to, already coerced to python_type; None if unset.
        self.remote_writable = False             # Slave role: whether the master may write this point.

    @property
    def address(self) -> int:
        return self.spec.address

    @property
    def is_pad(self) -> bool:
        return self.spec.is_pad

    def spec_fields(self) -> dict:
        """This register's entry in a CONFIGURE_REGISTERS 'tables' list."""
        fields = {'address': self.spec.address, 'data_type': self.spec.data_type.name, 'count': self.spec.count,
                  'word_order': self.spec.word_order}
        if self.spec.byte_swap:
            fields['byte_swap'] = True
        if getattr(self.spec, 'boolean', False):
            fields['boolean'] = True
        if self.spec.data_type is DATATYPE.STRING:
            fields['string_encoding'] = self.spec.string_encoding
        return fields

    def __repr__(self) -> str:
        return f'ModbusRegister({self.point_name!r}, {self.table.value}, {self.spec!r})'


class Modbus(ProxyBackedInterface, BasicRevert, BaseInterface):

    REGISTER_CONFIG_CLASS = ModbusPointConfig
    INTERFACE_CONFIG_CLASS = ModbusRemoteConfig
    PROXY_NAME, PROXY_LABEL = 'modbus', 'Modbus Proxy'
    REGISTER_METHOD, READ_METHOD, WRITE_METHOD = 'REGISTER_REMOTE', 'READ_REGISTERS', 'WRITE_REGISTERS'
    REQUEST_ERROR_KEY = 'device'
    # Device-level operations reachable through the platform driver's ``call`` RPC (see the methods at the end).
    interface_callable_methods = {'read_device_information', 'read_exception_status', 'modbus_diagnostics',
                                  'file_record', 'modbus_status'}
    # Legacy registry columns the platform driver should warn about, with what replaces them.
    LEGACY_COLUMN_HINTS = LEGACY_COLUMN_HINTS

    def __init__(self, config, *args, **kwargs):
        BaseInterface.__init__(self, config, *args, **kwargs)
        BasicRevert.__init__(self, **kwargs)
        self.config: ModbusRemoteConfig
        # Pads: registry rows with data type 'pad', read to keep polls contiguous but never published.
        self.pads: dict[Table, list[RegisterSpec]] = defaultdict(list)
        self.topics_by_address: dict[tuple[Table, int], str] = {}
        self.device_identification: dict | None = None     # FC43 objects, read at registration when configured
        if unknown := self.config.unknown_keys():
            _log.warning(f'{self.config.device_address}: configuration keys not used by the Modbus driver: '
                         f'{", ".join(unknown)}.')
        if self.config.is_server:
            # A served unit is read and written by topic, and the master's writes come back as pushes.
            self.READ_METHOD, self.WRITE_METHOD, self.PUSH_METHOD = 'READ_POINTS', 'WRITE_POINTS', 'RECEIVE_WRITES'
        self.init_proxy()

    @property
    def is_server(self) -> bool:
        return self.config.is_server

    # ------------------------------------------------------------------ registers

    def create_register(self, register_definition: ModbusPointConfig) -> ModbusRegister:
        point = register_definition
        type_text = point.data_type
        if point.table is Table.fifo_queue and not (type_text or '').strip():
            type_text = 'UINT16'                                 # a FIFO holds 16-bit registers; the type may be omitted
        try:
            data_type, count, little_endian = parse_type_spec(type_text)
        except ValueError as e:
            raise ValueError(f"Point {point.volttron_point_name}: {e}") from e
        is_pad = data_type is PAD
        if is_pad and point.table is None:
            raise ValueError(f"Pad {point.volttron_point_name} must name its table.")
        served = point.is_served
        if table_given := point.table:
            table = table_given
        elif served:
            table = self._default_served_table(data_type, point.remote_writable)
        else:
            table = self._default_table(data_type, point.writable)
        if point.writable and table.read_only and not served:
            raise ValueError(f"Point {point.volttron_point_name} is writable but the {table.value} table is read-only.")
        if table.is_bits and data_type not in (DATATYPE.BITS, PAD):
            raise ValueError(f"Point {point.volttron_point_name}: {table.value} table holds booleans, not {data_type.name}.")
        if point.bit is not None:
            if served or table.is_bits or table in (Table.exception_status, Table.fifo_queue) or is_pad:
                raise ValueError(f"Point {point.volttron_point_name}: Bit applies to a holding or input register of a"
                                 f" device this driver reads, not to the {table.value} table or a served unit.")
            if data_type not in (DATATYPE.UINT16, DATATYPE.INT16):
                raise ValueError(f"Point {point.volttron_point_name}: a Bit point's register is one 16-bit register,"
                                 f" not {data_type.name}.")
        if table is Table.exception_status:
            if served or point.writable:
                raise ValueError(f"Point {point.volttron_point_name}: exception_status is read from a device by FC07;"
                                 " it cannot be written or served.")
            spec = RegisterSpec(0, DATATYPE.UINT16)
            register = ModbusRegister(point.volttron_point_name, point.units, True, table, spec,
                                      description=point.description or point.notes)
            return register
        if table is Table.fifo_queue:
            if served or point.writable:
                raise ValueError(f"Point {point.volttron_point_name}: a fifo_queue is read from a device by FC24; it"
                                 " cannot be written or served.")
            if data_type not in (DATATYPE.UINT16, DATATYPE.INT16):
                raise ValueError(f"Point {point.volttron_point_name}: a FIFO queue holds 16-bit registers, read as"
                                 f" UINT16 (the default) or INT16, not {data_type.name}.")
            # Address is the FIFO pointer register, counted as a holding register under the device's addressing.
            spec = RegisterSpec(self.config.addressing.resolve(point.address, Table.holding), data_type)
            register = ModbusRegister(point.volttron_point_name, point.units, True, table, spec,
                                      description=point.description or point.notes)
            register.python_type = list                      # the queue's entries, oldest first
            return register
        byte_order = point.byte_order or self.config.byte_order
        if point.word_order:
            word_order = point.word_order.value
        elif point.mixed_endian:
            word_order = 'little'
        elif little_endian:
            word_order = 'little'          # legacy '<' struct types: little-endian byte stream, see RegisterSpec
        else:
            word_order = self.config.word_order.value
        try:
            spec = RegisterSpec(self.config.addressing.resolve(point.address, table), data_type,
                                count=point.count if point.count is not None else count,
                                word_order=word_order, string_encoding=point.string_encoding,
                                byte_swap=little_endian or byte_order is ByteOrder.little,
                                boolean=is_boolean_spelling(point.data_type))
        except ValueError as e:
            raise ValueError(f"Point {point.volttron_point_name}: {e}") from e

        if (point.writable and not is_pad and not served and spec.count > 1
                and self.config.write_mode is WriteMode.single):
            raise ValueError(f"Point {point.volttron_point_name} spans {spec.count} registers and is writable, which"
                             f" needs the multiple-write function, but write_mode is 'single'.")
        register = ModbusRegister(point.volttron_point_name, point.units, not point.writable, table, spec,
                                  description=point.description or point.notes, bit=point.bit)
        register.remote_writable = served and not is_pad and point.resolved_remote_writable(table)
        if point.writable and not is_pad and point.default_value not in (None, ''):
            try:
                register.default_value = self._coerce(register, point.default_value)
            except (TypeError, ValueError):
                _log.warning(f"Unable to set default value for {point.volttron_point_name}: bad default value"
                             f" {point.default_value!r} in configuration. Using default revert method.")
        return register

    def insert_register(self, register: BaseRegister, base_topic: str):
        register = cast(ModbusRegister, register)
        if register.is_pad:
            # Not a point: kept out of point_map so it is never read as a value. Its config row marked itself
            # inactive, so the platform never asks for it either.
            self.pads[register.table].append(register.spec)
            return
        super().insert_register(register, base_topic)
        topic = '/'.join([base_topic, register.point_name])
        if register.bit is None:
            self.topics_by_address[(register.table, register.address)] = topic
        if register.default_value is not None:
            self.set_default(topic, register.default_value)     # Revert values are tracked by full topic.

    def prepare_registry_config(self, registry_config: list[dict], remote_config=None) -> list[dict]:
        """Complete incomplete registry rows from the optional modbus_tk-style register_map (see merge_register_map).

        The map is taken from the remote configuration accompanying this registry when the platform supplies one (it
        may be newer than self.config during an update), otherwise from this interface's configuration.
        """
        if remote_config is not None and hasattr(remote_config, 'register_map'):
            register_map = normalize_register_map(remote_config.register_map, str(self.config.device_address))
        else:
            register_map = self.config.register_map
        rows = merge_register_map(registry_config, register_map, str(self.config.device_address))
        role = getattr(remote_config, 'driver_role', None) if remote_config is not None else self.config.driver_role
        role = getattr(role, 'value', role)
        if ROLE_ALIASES.get(role, role) != DriverRole.slave.value:
            return self._collapse_duplicate_addresses(rows)
        # Served rows take the server data source and default to being writable by the platform (they are what it
        # serves). A polling data source (a registry shared with the client role, where it says how often a master
        # reads) means nothing to a served unit, so it is replaced; static and never_poll are kept.
        prepared = []
        for row in rows:
            row = dict(row)
            source = next((row[key] for key in ('data_source', 'Data Source') if row.get(key) not in (None, '')), None)
            if source is None or str(getattr(source, 'value', source)).strip().lower() in _POLLED_SOURCES:
                row.pop('Data Source', None)
                row['data_source'] = 'server'
            if all(row.get(key) in (None, '') for key in ('writable', 'Writable')):
                row['writable'] = True
            prepared.append(row)
        return prepared

    def _collapse_duplicate_addresses(self, rows: list[dict]) -> list[dict]:
        """Two rows naming the same register: the later becomes a derived point (``value_of`` the first) when the two
        declare the register alike and the first carries no transform of its own; otherwise it is dropped. Either
        way the device configures, and the log says what to write instead. Pads, bit points and exception-status
        rows are left alone (they share registers by design)."""
        seen: dict[tuple[Table, int], tuple[str, Any, int | None, str]] = {}
        out = []
        device = str(self.config.device_address)
        for row in rows:
            try:
                cfg = ModbusPointConfig(**row)
                if (cfg.is_pad or cfg.bit is not None or cfg.table in (Table.exception_status, Table.fifo_queue) or cfg.is_served
                        or cfg.data_source is DataSource.VIRTUAL):
                    raise LookupError                       # shares a register by design, or has no register at all
                data_type, count, _ = parse_type_spec(cfg.data_type)
                table = cfg.table or self._default_table(data_type, cfg.writable)
                address = self.config.addressing.resolve(cfg.address, table)
            except Exception:                                   # not a row this concerns, or one validation will report
                out.append(row)
                continue
            key, count = (table, address), cfg.count if cfg.count is not None else count
            if key not in seen:
                seen[key] = (cfg.volttron_point_name, data_type, count, (cfg.transform or '').strip())
                out.append(row)
                continue
            first_name, first_type, first_count, first_transform = seen[key]
            name = cfg.volttron_point_name
            if (data_type, count) == (first_type, first_count) and not first_transform:
                reference = first_name if first_name.isidentifier() else repr(first_name)
                chain = f'value_of({reference})'
                existing = (cfg.transform or '').strip()
                if existing:
                    inner = existing[len('transform('):-1] if existing.startswith('transform(') and existing.endswith(')') else existing
                    chain = f'transform({chain}, {inner})'
                converted = {k: v for k, v in row.items()
                             if k not in ('data_source', 'Data Source', 'transform', 'Transform')}
                converted.update({'data_source': 'virtual', 'transform': chain})
                _log.warning(f"{device}: {name} names the same {table.value} register {cfg.address} as {first_name};"
                             f" it is read as a derived point with Transform {chain!r}. Write that in the registry"
                             " (Data Source virtual) if this is intended.")
                out.append(converted)
            else:
                _log.warning(f"{device}: dropping {name}: it names the same {table.value} register {cfg.address} as"
                             f" {first_name} but declares it differently, or {first_name} has a transform of its own."
                             f" Make {name} a derived point (Data Source virtual, Transform value_of({first_name}) ...)"
                             " or give it its own register.")
        return out

    # ------------------------------------------------------------------ the proxy exchange, in Modbus terms

    def identity_fields(self) -> dict:
        return self.config.device_fields()

    def registration_payload(self) -> dict:
        """This device's client settings and its register data types, by table; a served unit's rows add the topic,
        whether the master may write the point, and its starting value."""
        tables: dict[str, list[dict]] = defaultdict(list)
        declared: dict[tuple[Table, int], tuple[dict, str]] = {}
        for topic, register in self.point_map.items():
            if register.table in (Table.exception_status, Table.fifo_queue):
                continue                                        # FC07 has no register to declare; FC24 is read by pointer
            fields = register.spec_fields()
            if self.is_server:
                fields.update({'topic': topic, 'remote_writable': register.remote_writable, 'initial_value': register.default_value})
            key = (register.table, register.address)
            if key in declared:
                # Several points may share one register (a word and its bits); they must agree on what it is.
                earlier, earlier_topic = declared[key]
                if earlier != fields:
                    raise ValueError(f'{topic} and {earlier_topic} declare the same {register.table.value} register'
                                     f' {register.address} differently: {fields} vs {earlier}.')
                continue
            declared[key] = (fields, topic)
            tables[register.table.value].append(fields)
        for table, pads in self.pads.items():
            tables[table.value].extend({'address': pad.address, 'data_type': 'PAD', 'count': pad.count} for pad in pads)
        if self.is_server:
            return {**self.config.device_fields(), **self.config.listener_options(), 'tables': dict(tables),
                    'values': self.tree_values()}
        return {**self.config.device_fields(), **self.config.client_options(),
                'unit_id': self.config.unit_id, 'max_gap': self.config.max_gap, 'tables': dict(tables), 'clear_others': True}

    def after_registration(self, result: dict, initial_setup: bool):
        if self.is_server:
            where = (self.config.device_address if self.config.transport_protocol is TransportProtocol.serial
                     else f"{self.config.bind_host}:{result.get('port', self.config.resolved_port)}")
            _log.info(f"Modbus unit {self.config.unit_id} is served over {self.config.transport_protocol.value} on {where}"
                      f" by the proxy as {result.get('server')}: {result.get('configured')}.")
            return
        for table, summary in (result.get('configured') or {}).items():
            _log.info(f"Modbus {self.config.device_address} unit {self.config.unit_id} {table} table:"
                      f" {summary.get('specs')} points, {summary.get('pads')} pads,"
                      f" {len(summary.get('blocks', []))} request(s) per poll.")
        if self.config.device_identification:
            objects = self._read_identification()
            if objects:
                self.device_identification = objects
                _log.info(f"Modbus {self.config.device_address} unit {self.config.unit_id} identifies itself as: "
                          + ', '.join(f'{k}={v}' for k, v in objects.items()))

    def _read_identification(self) -> dict:
        """The basic and regular FC43 objects, merged; what the device did not answer is left out."""
        objects: dict = {}
        for read_code in (1, 2):
            result, errors = self.request('READ_DEVICE_INFORMATION', {'read_code': read_code}, ['device_information'])
            if errors:
                if read_code == 1:
                    _log.warning(f'{self.config.device_address}: device identification not read: {errors}')
                break
            objects.update((result or {}).get('objects') or {})
        return objects

    def split_reads(self, topics: list[str], **kwargs) -> list[tuple[dict, list[str]]]:
        """One READ_REGISTERS per table; a partial table names its queries, a whole one lets the proxy use its blocks.
        A served unit is read by topic in one request."""
        if self.is_server:
            return ProxyBackedInterface.split_reads(self, topics, **kwargs)
        by_table: dict[Table, list[str]] = defaultdict(list)
        for topic in topics:
            by_table[cast(ModbusRegister, self.point_map[topic]).table].append(topic)
        batches = []
        for table, batch in by_table.items():
            if table is Table.exception_status:
                batches.append(({'register_map': table.value, 'queries': [[0, 1]]}, batch))      # FC07: one raw value
                continue
            if table is Table.fifo_queue:                                   # FC24: one request per queue, kept whole
                for topic in batch:
                    address = cast(ModbusRegister, self.point_map[topic]).address
                    batches.append(({'register_map': table.value, 'queries': [[address, 1]]}, [topic]))
                continue
            payload = {'register_map': table.value, 'decode': True}         # the header's remote id names device and unit
            if len(batch) < self._point_count(table):
                payload['queries'] = self._queries_for(table, [cast(ModbusRegister, self.point_map[t]) for t in batch])
            batches.append((payload, batch))
        return batches

    def interpret_read(self, topics: list[str], result: Any, request_errors: Any) -> tuple[dict, dict]:
        """A raw FC07 reply is a list holding the one status value, a raw FC24 reply the list of queue entries; every
        other table answers by address."""
        table = cast(ModbusRegister, self.point_map[topics[0]]).table if topics else None
        if table is Table.exception_status:
            if isinstance(result, list) and result and isinstance(result[0], list) and result[0]:
                return {topic: int(result[0][0]) for topic in topics}, {}
            return {}, {topic: self._raw_read_error(request_errors) for topic in topics}
        if table is Table.fifo_queue:                            # one topic per request; an empty queue is a value
            if isinstance(result, list) and result and isinstance(result[0], list):
                register = cast(ModbusRegister, self.point_map[topics[0]])
                signed = register.spec.data_type is DATATYPE.INT16
                values = [int(v) - 0x10000 if signed and int(v) >= 0x8000 else int(v) for v in result[0]]
                return {topics[0]: values}, {}
            return {}, {topic: self._raw_read_error(request_errors) for topic in topics}
        return ProxyBackedInterface.interpret_read(self, topics, result, request_errors)

    @staticmethod
    def _raw_read_error(request_errors: Any) -> str:
        if isinstance(request_errors, list) and request_errors and request_errors[0]:
            return str(request_errors[0])
        return str(request_errors or 'No value returned by the Modbus Proxy.')

    def read_result(self, register: BaseRegister, entry: Any) -> Any:
        """A bit point takes its bit from the decoded word of the register it shares."""
        register = cast(ModbusRegister, register)
        if register.bit is not None:
            return bool(int(entry) >> register.bit & 1)
        return entry

    def read_key(self, topic: str, register: BaseRegister) -> str:
        if self.is_server:
            return topic
        return str(cast(ModbusRegister, register).address)      # replies are keyed by register address

    def read_error(self, topic: str, register: BaseRegister, request_errors: Any) -> str:
        if isinstance(request_errors, dict) and topic in request_errors:
            return str(request_errors[topic])
        if self.is_server:
            return ProxyBackedInterface.read_error(self, topic, register, request_errors)
        return self._describe_read_error(cast(ModbusRegister, register), request_errors)

    def coerce(self, register: BaseRegister, value: Any) -> Any:
        register = cast(ModbusRegister, register)
        try:
            # Values may arrive as strings (e.g., from vctl); the proxy needs the register's Python type.
            return self._coerce(register, value)
        except (TypeError, ValueError) as e:
            raise PointError(f'Value {value!r} is not valid for this point ({register.python_type.__name__}): {e}') from e

    def split_writes(self, items: list[tuple[str, Any]], **kwargs) -> list[tuple[dict, list[tuple[str, Any]]]]:
        """One WRITE_REGISTERS per table, with the encoded values by address. A served unit takes every value by topic
        in one request."""
        if self.is_server:
            return ProxyBackedInterface.split_writes(self, items, **kwargs)
        by_table: dict[Table, list[tuple[str, Any]]] = defaultdict(list)
        for topic, value in items:
            by_table[cast(ModbusRegister, self.point_map[topic]).table].append((topic, value))
        def query(topic: str, value: Any) -> list:
            register = cast(ModbusRegister, self.point_map[topic])
            if register.bit is not None:
                return [register.address, None, bool(value), register.bit]         # one bit: FC22 or read-modify-write
            return [register.address, None, value]
        return [({'register_map': table.value, 'encode': True, 'write_mode': self.config.write_mode.value,
                  'queries': [query(t, v) for t, v in batch]}, batch)
                for table, batch in by_table.items()]

    def interpret_write(self, items: list[tuple[str, Any]], result: Any, request_errors: Any) -> tuple[dict, dict]:
        """The proxy answers a write with positional acknowledgements and errors, one per query. A served unit answers
        by topic; its stored values are reflected into the equipment tree at once."""
        if self.is_server:
            results, errors = ProxyBackedInterface.interpret_write(self, items, result, request_errors)
            if results:
                self.driver_agent.publish_push(dict(results))
            return results, errors
        results, errors = {}, {}
        if isinstance(request_errors, dict) and not isinstance(result, list):
            return results, dict(request_errors)                 # Whole-request failure, already keyed by topic.
        for index, (topic, value) in enumerate(items):
            error = request_errors[index] if isinstance(request_errors, list) and index < len(request_errors) else None
            if error is None and isinstance(result, list) and index < len(result) and result[index] is not None:
                results[topic] = value                           # Modbus does not echo values; report what was requested.
            else:
                errors[topic] = error if error is not None else 'Write not acknowledged by the Modbus Proxy.'
        return results, errors

    def _queries_for(self, table: Table, registers: list[ModbusRegister]) -> list[list[int]]:
        """One (start, count) per requested point, plus any configured pads lying between them.

        The proxy merges these into the fewest requests. Including the pads lets an explicitly padded gap merge
        even when only some of a table's points are polled.
        """
        queries = [[r.address, r.spec.count] for r in registers]
        first, last = min(r.address for r in registers), max(r.spec.end for r in registers)
        queries.extend([p.address, p.count] for p in self.pads.get(table, ()) if first < p.address < last)
        return queries

    def _point_count(self, table: Table) -> int:
        return sum(1 for r in self.point_map.values() if r.table is table)

    # ------------------------------------------------------------------ device-level operations (the ``call`` RPC)
    def _device_topics(self, topics: list[str]) -> list[str]:
        """The device topics the given point or device topics belong to; this remote's devices when none are given."""
        found = []
        for topic in topics or []:
            device = topic.rsplit('/', 1)[0] if topic in self.point_map else topic
            if device not in found:
                found.append(device)
        if not found:
            found = [getattr(node, 'identifier', str(self.config.device_address))
                     for node in getattr(self.driver_agent, 'equipment', ())] or [str(self.config.device_address)]
        return found

    def _device_call(self, topics: list[str], method: str, payload: dict, error_key: str) -> tuple[dict, dict]:
        self._require_peer()
        result, errors = self.request(method, payload, [error_key])
        devices = self._device_topics(topics)
        if errors:
            return {}, {device: str(errors.get(error_key, errors)) for device in devices}
        return {device: result for device in devices}, {}

    def read_device_information(self, topics: list[str], read_code: int = 1, object_id: int = 0) -> tuple[dict, dict]:
        """FC43/14: read_code 1 basic (vendor, product code, revision), 2 regular (URL, product, model, application),
        3 extended (device-specific), 4 one object named by object_id."""
        return self._device_call(topics, 'READ_DEVICE_INFORMATION', {'read_code': int(read_code), 'object_id': int(object_id)},
                                 'device_information')

    def read_exception_status(self, topics: list[str]) -> tuple[dict, dict]:
        """FC07: the unit's eight exception status bits, as an integer and a list of booleans."""
        return self._device_call(topics, 'READ_EXCEPTION_STATUS', {}, 'exception_status')

    def modbus_diagnostics(self, topics: list[str], function: str, **arguments) -> tuple[dict, dict]:
        """FC08 sub-functions, FC17 report server id and FC11/FC12 event counters, by name (query_data, clear_counters,
        bus_message_count, report_device_id, comm_event_counter ...)."""
        return self._device_call(topics, 'DIAGNOSTICS', {'function': function, 'arguments': arguments}, 'diagnostics')

    def file_record(self, topics: list[str], action: str = 'read', records: list[dict] | None = None) -> tuple[dict, dict]:
        """FC20/FC21: read or write file records (file_number, record_number, record_length; record_data for a write)."""
        return self._device_call(topics, 'FILE_RECORD', {'action': action, 'records': records or []}, 'file_record')

    def modbus_status(self, topics: list[str]) -> tuple[dict, dict]:
        """The proxy's health counters for this device's connection and unit."""
        return self._device_call(topics, 'CLIENT_STATUS', {}, 'status')

    def health(self) -> dict:
        """Protocol health for the base driver's remote health record: the proxy's counters for this connection and
        unit, the write functions the unit refused, and the device identification when it was read."""
        health: dict = {'protocol': 'modbus', 'transport': self.config.transport_protocol.value,
                        'device_address': self.config.device_address, 'unit_id': self.config.unit_id}
        if self.device_identification:
            health['device_identification'] = self.device_identification
        if self.proxy_peer is None:
            health['proxy'] = 'not connected'
            return health
        result, errors = self.request('CLIENT_STATUS', {}, ['status'])
        if errors:
            health['proxy'] = f'status unavailable: {errors}'
        elif isinstance(result, dict):
            unit = (result.get('units') or {}).get(str(self.config.unit_id), {})
            health.update({'connected': result.get('connected'), 'connection': result.get('connection'), 'unit': unit,
                           'refused_single_writes': result.get('refused_single_writes'),
                           'refused_multiple_writes': result.get('refused_multiple_writes'),
                           'refused_mask_writes': result.get('refused_mask_writes')})
        return health

    @staticmethod
    def _describe_read_error(register: ModbusRegister, request_errors: dict) -> str:
        # Request errors are keyed by the start address of the failed request, which may precede the point.
        if isinstance(request_errors, dict):
            for start, message in request_errors.items():
                try:
                    if int(start) <= register.address:
                        return f'Request starting at {start} failed: {message}'
                except (TypeError, ValueError):
                    continue
            if request_errors:
                return f'Read failed: {request_errors}'
        return 'No value returned by the Modbus Proxy.'

    # ------------------------------------------------------------------ helpers

    @staticmethod
    def _default_table(data_type, writable: bool) -> Table:
        if data_type is DATATYPE.BITS:
            return Table.coil if writable else Table.discrete_input
        return Table.holding if writable else Table.input

    @staticmethod
    def _default_served_table(data_type, remote_writable: bool | None) -> Table:
        """A served point goes to a writable table only when the master may write it; telemetry is served as inputs."""
        if data_type is DATATYPE.BITS:
            return Table.coil if remote_writable else Table.discrete_input
        return Table.holding if remote_writable else Table.input

    @staticmethod
    def _coerce(register: ModbusRegister, value: Any):
        if isinstance(value, (list, tuple)):
            return [Modbus._coerce_scalar(register.python_type, v) for v in value]
        return Modbus._coerce_scalar(register.python_type, value)

    @staticmethod
    def _coerce_scalar(python_type: type, value: Any):
        if python_type is bool:
            if isinstance(value, str):
                lowered = value.strip().lower()
                if lowered in ('true', 't', 'on', 'yes', '1'):
                    return True
                if lowered in ('false', 'f', 'off', 'no', '0', ''):
                    return False
                raise ValueError(value)
            # True or False, 0 or 1. bool() would take NaN, 0.5 and 2 as True.
            if isinstance(value, bool) or (isinstance(value, (int, float)) and value in (0, 1)):
                return bool(value)
            raise ValueError('not a bit (True, False, 0 or 1)')
        if isinstance(value, bool):
            # int(True) is 1; a registry that means a boolean as a number says so with a Transform.
            raise ValueError('boolean given for a numeric point')
        if python_type is int and isinstance(value, str):
            return int(value, 0)            # accepts '7', '0x10'
        return python_type(value)

    @classmethod
    def unique_remote_id(cls, config_name: str, config) -> tuple:
        """Identifies the remote: one DriverAgent per Modbus unit reached, or per listener and unit served."""
        cfg = cls.INTERFACE_CONFIG_CLASS(**config.model_dump())
        if cfg.is_server:
            if cfg.transport_protocol is TransportProtocol.serial:
                return 'modbus', 'slave', 'serial', cfg.device_address, cfg.unit_id
            return 'modbus', 'slave', cfg.transport_protocol.value, cfg.bind_host, cfg.resolved_port, cfg.unit_id
        if cfg.transport_protocol is TransportProtocol.serial:
            return cfg.transport_protocol.value, cfg.device_address, cfg.unit_id
        return cfg.transport_protocol.value, cfg.device_address, cfg.resolved_port, cfg.unit_id
