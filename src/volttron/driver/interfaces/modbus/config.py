"""Configuration models for the Modbus driver interface: one registry row and one remote, which is either a device this
driver reaches as a master (``driver_role: master``, the default) or a Modbus TCP unit this driver serves to a remote
master (``driver_role: slave``)."""
import logging
import re

from enum import Enum
from typing import Any

from pydantic import AliasChoices, Field, field_validator, model_validator

from volttron.driver.base.config import DataSource, PointConfig, RemoteConfig

_log = logging.getLogger(__name__)


class DriverRole(str, Enum):
    """Which side of Modbus this remote is. ``client``, ``server`` and ``outstation`` are accepted spellings."""
    master = 'master'
    slave = 'slave'


ROLE_ALIASES = {'client': 'master', 'server': 'slave', 'outstation': 'slave'}


class Table(str, Enum):
    """The four Modbus data tables, named as the Modbus Protocol Proxy knows them, plus two addressless or
    pointer-addressed reads: ``exception_status``, the eight device-defined status bits FC07 returns as one integer
    point, and ``fifo_queue``, the contents of the FIFO at a pointer register (FC24) as a list point."""
    coil = 'coil'
    discrete_input = 'discrete_input'
    holding = 'holding'
    input = 'input'
    exception_status = 'exception_status'
    fifo_queue = 'fifo_queue'

    @property
    def read_only(self) -> bool:
        return self in (Table.discrete_input, Table.input, Table.exception_status, Table.fifo_queue)

    @property
    def is_bits(self) -> bool:
        return self in (Table.coil, Table.discrete_input)

    @property
    def is_register_table(self) -> bool:
        """Holds registers the proxy declares and polls by address."""
        return self in (Table.coil, Table.discrete_input, Table.holding, Table.input)


# Accepted spellings of table names, including those used by the modbus_tk driver.
TABLE_ALIASES: dict[str, Table] = {
    'coil': Table.coil, 'coils': Table.coil, 'discrete_output_coils': Table.coil, 'discrete_output': Table.coil,
    'discrete_input': Table.discrete_input, 'discrete_inputs': Table.discrete_input, 'contact': Table.discrete_input,
    'contacts': Table.discrete_input, 'discrete_input_contacts': Table.discrete_input,
    'holding': Table.holding, 'holding_register': Table.holding, 'holding_registers': Table.holding,
    'analog_output_holding_registers': Table.holding, 'analog_output': Table.holding,
    'input': Table.input, 'input_register': Table.input, 'input_registers': Table.input,
    'analog_input_registers': Table.input, 'analog_input': Table.input,
    'exception_status': Table.exception_status, 'exception': Table.exception_status,
    'fifo_queue': Table.fifo_queue, 'fifo': Table.fifo_queue,
}

# First address of each table in "Modbus addressing" (e.g., 40001 is the first holding register).
TABLE_BASE_ADDRESS: dict[Table, int] = {Table.coil: 1, Table.discrete_input: 10001, Table.input: 30001,
                                        Table.holding: 40001}


class Addressing(str, Enum):
    """How addresses in the registry are expressed.

    offset: the zero-based protocol address (default; 'exact' is accepted as a synonym).
    offset_plus: one-based, as printed in many vendor manuals; 1 is subtracted.
    address: table-prefixed one-based (1, 10001, 30001, 40001 ranges); the table base is subtracted.
    """
    offset = 'offset'
    offset_plus = 'offset_plus'
    address = 'address'

    def resolve(self, address: int, table: Table) -> int:
        match self:
            case Addressing.offset:
                resolved = address
            case Addressing.offset_plus:
                resolved = address - 1
            case Addressing.address:
                resolved = address - TABLE_BASE_ADDRESS[table]
        if resolved < 0:
            raise ValueError(f"Address {address} is out of range for the {table.value} table with {self.value} addressing.")
        return resolved


class WordOrder(str, Enum):
    big = 'big'
    little = 'little'


class ByteOrder(str, Enum):
    """Order of the two bytes within each register. ``little`` swaps them (the proxy's byte_swap)."""
    big = 'big'
    little = 'little'


_BYTE_ORDER_SPELLINGS = {'big': 'big', '>': 'big', 'be': 'big', 'little': 'little', '<': 'little', 'le': 'little'}
_WORD_ORDER_SPELLINGS = {'big': 'big', '>': 'big', 'high': 'big', 'little': 'little', '<': 'little', 'le': 'little', 'low': 'little'}
# Keys of the legacy drivers' device configurations that mean nothing here, with what replaces them.
LEGACY_REMOTE_KEYS = {
    'xonxoff': 'software flow control is not available in pymodbus; the key is ignored',
    'name': 'the device is named by its topic; the key is ignored',
    'device_type': 'the key is ignored (transport_protocol names the transport)',
    'retry_backoff': 'pymodbus spaces reconnects with its own exponential backoff; the key is ignored',
    'precision': 'use round(n) in the Transform column',
}
# Legacy registry columns that mean nothing here, with what replaces them.
LEGACY_COLUMN_HINTS = {
    'precision': 'use round(n) in the Transform column',
    'mixed': 'use Mixed Endian or Word Order',
}
_SERIAL_DEVICE = re.compile(r'^(/dev/|COM\d+$|\\\\\.\\COM\d+$)', re.IGNORECASE)


class WriteMode(str, Enum):
    """Which Modbus write functions the proxy uses for this device.

    auto: FC06/FC05 for one register or coil, FC16/FC15 for more; a unit that refuses one form with ILLEGAL FUNCTION
    is retried with the other and remembered. multiple: always FC16/FC15 (some meters reject FC06). single: always
    FC06/FC05, so a writable value may not span registers (modbus_tk's ``write_multiple_registers: false``).
    """
    auto = 'auto'
    single = 'single'
    multiple = 'multiple'


class Parity(str, Enum):
    none = 'none'
    even = 'even'
    odd = 'odd'
    mark = 'mark'
    space = 'space'

    @property
    def pymodbus(self) -> str:
        return self.value[0].upper()


class StopBits(float, Enum):
    one = 1
    one_point_five = 1.5
    two = 2


class TransportProtocol(str, Enum):
    tcp = 'tcp'
    udp = 'udp'
    serial = 'serial'
    tls = 'tls'


def _lower_or_none(v):
    if v is None or (isinstance(v, str) and not v.strip()):
        return None
    return v.strip().lower() if isinstance(v, str) else v


# Accepted spellings of the registry columns the driver itself needs to look up before validation. These must
# agree with the validation_alias choices on ModbusPointConfig and PointConfig below.
_DATA_TYPE_KEYS = ('data_type', 'Data Type', 'data_format', 'Data Format', 'modbus_register', 'Modbus Register',
                   'type', 'Type')
_ADDRESS_KEYS = ('address', 'point_address', 'Address', 'Point Address')
_REGISTER_NAME_KEYS = ('register_name', 'Register Name')
_POINT_NAME_KEYS = ('volttron_point_name', 'Volttron Point Name')
_PAD_TYPE_NAMES = ('pad', 'padding', 'reserved', 'skip')


def is_pad_type(data_type: str) -> bool:
    return data_type.strip().lower().split('[')[0].strip() in _PAD_TYPE_NAMES


def _is_blank(value) -> bool:
    return value is None or (isinstance(value, str) and not value.strip())


def _first_value(row: dict, keys: tuple[str, ...]):
    """The first non-blank value in row under any of keys, or None."""
    return next((row[k] for k in keys if k in row and not _is_blank(row[k])), None)


def register_name_of(row: dict) -> str | None:
    name = _first_value(row, _REGISTER_NAME_KEYS)
    return str(name).strip() if name is not None else None


_DATA_SOURCE_KEYS = ('data_source', 'Data Source')


def row_is_virtual(row: dict) -> bool:
    """A virtual point (held by the framework, never by this interface) needs no address or data type."""
    source = _first_value(row, _DATA_SOURCE_KEYS)
    return source is not None and str(getattr(source, 'value', source)).strip().lower() == 'virtual'


def row_is_complete(row: dict) -> bool:
    """Whether a registry row can be validated on its own: it names an address and a data type (or a Bit, whose
    register is a uint16), or it is a virtual point."""
    if row_is_virtual(row):
        return True
    return _first_value(row, _ADDRESS_KEYS) is not None and (_first_value(row, _DATA_TYPE_KEYS) is not None
                                                             or _first_value(row, ('bit', 'Bit')) is not None)


def _describe_row(row: dict) -> str:
    name = _first_value(row, _POINT_NAME_KEYS) or register_name_of(row)
    return repr(name) if name is not None else repr(row)


def normalize_register_map(value, device: str = '') -> list[dict] | None:
    """The register_map setting as a list of rows, or None.

    The configuration store replaces a ``config://`` reference with the referenced file's rows before the driver sees
    it, so a string here means the reference was not resolved (usually because no such config exists in the store).
    """
    if value is None:
        return None
    if isinstance(value, str):
        _log.error(f"{device}: register_map {value!r} was not resolved to a register map. Check that the referenced"
                   " configuration exists in the store. Continuing without a register map.")
        return None
    if isinstance(value, dict):
        value = [value]
    if not isinstance(value, list) or not all(isinstance(row, dict) for row in value):
        raise ValueError('register_map must be a config:// reference to a CSV file or a list of register rows.')
    return value


def merge_register_map(rows: list[dict], register_map: list[dict] | None, device: str = '') -> list[dict]:
    """Complete registry rows from a modbus_tk-style register map.

    A row which already names an address and a data type is used as-is, so the map is never required. Any other
    row is completed from the map row with the same Register Name; where both name a field, the registry row wins,
    as in modbus_tk (blank registry cells do not override the map). Rows that cannot be completed are dropped with a
    warning, and the remaining rows are returned.
    """
    if all(row_is_complete(row) for row in rows):
        return list(rows)
    map_rows: dict[str, dict] = {}
    for map_row in register_map or []:
        name = register_name_of(map_row)
        if name is None:
            _log.warning(f"{device}: ignoring register_map row with no Register Name: {map_row!r}")
        else:
            map_rows[name] = map_row
    merged = []
    for row in rows:
        if row_is_complete(row):
            merged.append(row)
            continue
        name = register_name_of(row)
        map_row = map_rows.get(name) if name is not None else None
        if map_row is None:
            if not register_map:
                reason = 'no register_map is configured'
            elif name is None:
                reason = 'it has no Register Name to look up in the register_map'
            else:
                reason = f'no register_map row is named {name!r}'
            _log.warning(f"{device}: dropping registry row {_describe_row(row)}: it lacks an address or data type"
                         f" and {reason}.")
            continue
        merged.append({**map_row, **{k: v for k, v in row.items() if not _is_blank(v)}})
    return merged


class ModbusPointConfig(PointConfig):
    address: int = Field(validation_alias=AliasChoices('address', 'point_address', 'Address', 'Point Address'))
    # Any spelling accepted by the proxy's parse_data_type: pymodbus names (UINT16), modbus_tk names (float,
    # string[8]), or struct formats (>f, 4H). A data_type of 'pad' marks registers to read but not publish.
    data_type: str = Field(validation_alias=AliasChoices('data_type', 'Data Type', 'data_format', 'Data Format',
                                                         'modbus_register', 'Modbus Register', 'type', 'Type'))
    # Number of registers (or coils); usually implied by data_type. Required for strings without a length.
    count: int | None = Field(default=None, validation_alias=AliasChoices('count', 'Count', 'length', 'Length'))
    # Defaults from data_type and writable when omitted: booleans go to coil/discrete_input, all else to
    # holding/input.
    table: Table | None = Field(default=None, validation_alias=AliasChoices('table', 'Table'))
    word_order: WordOrder | None = Field(default=None, validation_alias=AliasChoices('word_order', 'Word Order'))
    # Order of the bytes within each register; 'little' swaps them. Defaults from the device's byte_order.
    byte_order: ByteOrder | None = Field(default=None, validation_alias=AliasChoices('byte_order', 'Byte Order'))
    # Legacy spelling of word_order='little'.
    mixed_endian: bool = Field(default=False, validation_alias=AliasChoices('mixed_endian', 'Mixed Endian', 'mixed'))
    # One bit of a holding or input register as a boolean point of its own: the register is Point Address, the bit
    # 0 (least significant) to 15. Written with FC22 mask write (or read-modify-write) so the other bits are kept.
    bit: int | None = Field(default=None, ge=0, le=15, validation_alias=AliasChoices('bit', 'Bit'))
    string_encoding: str = Field(default='utf-8', validation_alias=AliasChoices('string_encoding', 'String Encoding'))
    default_value: Any = Field(default=None, validation_alias=AliasChoices('default_value', 'Default Value'))
    description: str = Field(default='', validation_alias=AliasChoices('description', 'Description'))
    # Kept for modbus_tk registry compatibility; a synonym for reference_point_name.
    register_name: str = Field(default='', validation_alias=AliasChoices('register_name', 'Register Name'))
    # The Transform column (modbus_tk's scale(0.1), mod10k(True), scale_reg(...) and the rest) is PointConfig.transform,
    # compiled and applied by the base driver's DriverAgent; this interface reads and writes raw register values only.

    @model_validator(mode='before')
    @classmethod
    def _pads_are_not_points(cls, data):
        """A pad row describes registers to read through, not a point.

        The platform builds its equipment tree from these configs before the interface sees them, so the row marks
        itself inactive and never-polled here. It is then never scheduled, published, or requested from the interface.
        """
        if isinstance(data, dict):
            data_type = next((data[k] for k in _DATA_TYPE_KEYS if k in data), None)
            if isinstance(data_type, str) and is_pad_type(data_type):
                overridden = ('active', 'data_source', 'Data Source', 'writable', 'Writable')
                data = {**{k: v for k, v in data.items() if k not in overridden},
                        'active': False, 'data_source': 'never_poll', 'writable': False}
        return data

    @model_validator(mode='before')
    @classmethod
    def _register_name_as_point_name(cls, data):
        """A row with a Register Name but no Volttron Point Name is published under its Register Name.

        Volttron Point Name is always used when present. modbus_tk registries commonly carried both, but a map file
        used directly as the registry has only Register Name.
        """
        if isinstance(data, dict) and _first_value(data, _POINT_NAME_KEYS) is None:
            register_name = register_name_of(data)
            if register_name is not None:
                data = {k: v for k, v in data.items() if k not in _POINT_NAME_KEYS}
                data['volttron_point_name'] = register_name
        return data

    @field_validator('address', mode='before')
    @classmethod
    def _parse_address(cls, v):
        """Addresses may be decimal or, as in modbus_tk register maps, hexadecimal such as 0x200."""
        if isinstance(v, str):
            v = v.strip()
            if v.lower().startswith('0x'):
                return int(v, 16)
        return v

    @field_validator('table', mode='before')
    @classmethod
    def _normalize_table(cls, v):
        v = _lower_or_none(v)
        if v is None or isinstance(v, Table):
            return v
        try:
            return TABLE_ALIASES[v.replace(' ', '_').replace('-', '_')]
        except KeyError:
            raise ValueError(f"Unknown Modbus table {v!r}. Use one of: {', '.join(t.value for t in Table)}")

    @field_validator('word_order', mode='before')
    @classmethod
    def _normalize_word_order(cls, v):
        v = _lower_or_none(v)
        return _WORD_ORDER_SPELLINGS.get(v, v) if isinstance(v, str) else v

    @field_validator('byte_order', mode='before')
    @classmethod
    def _normalize_byte_order(cls, v):
        v = _lower_or_none(v)
        return _BYTE_ORDER_SPELLINGS.get(v, v) if isinstance(v, str) else v

    @field_validator('bit', mode='before')
    @classmethod
    def _empty_bit(cls, v):
        return None if v == '' else v

    @model_validator(mode='before')
    @classmethod
    def _virtual_points_need_no_register(cls, data):
        """A virtual row is never handed to this interface; blank address and type get placeholders so it validates."""
        if isinstance(data, dict) and row_is_virtual(data):
            data = dict(data)
            if _first_value(data, _ADDRESS_KEYS) is None:
                data = {k: v for k, v in data.items() if k not in _ADDRESS_KEYS}
                data['address'] = 0
            if _first_value(data, _DATA_TYPE_KEYS) is None:
                data = {k: v for k, v in data.items() if k not in _DATA_TYPE_KEYS}
                data['data_type'] = 'uint16'
            data = {k: v for k, v in data.items() if k not in ('table', 'Table') or v not in (None, '')}
        return data

    @model_validator(mode='before')
    @classmethod
    def _bit_points_default_to_uint16(cls, data):
        """A Bit row names the register, so its data type may be left blank: the register is read as a uint16."""
        if isinstance(data, dict) and _first_value(data, ('bit', 'Bit')) is not None \
                and _first_value(data, _DATA_TYPE_KEYS) is None:
            data = {k: v for k, v in data.items() if k not in _DATA_TYPE_KEYS}
            data['data_type'] = 'uint16'
        return data

    @field_validator('count', mode='before')
    @classmethod
    def _empty_count(cls, v):
        return None if v == '' else v

    @property
    def is_pad(self) -> bool:
        return is_pad_type(self.data_type)

    @property
    def is_served(self) -> bool:
        """A served point (``data_source: server``) of a unit this driver serves."""
        return self.data_source is DataSource.SERVER

    def resolved_remote_writable(self, table: Table) -> bool:
        """Whether a remote master may write this served point: as configured, else when its table is writable."""
        return self.remote_writable if self.remote_writable is not None else not table.read_only


class ModbusRemoteConfig(RemoteConfig):
    driver_role: DriverRole = Field(default=DriverRole.master,
                                    description='master reaches a unit; slave serves the registry as a unit of its '
                                                'own.',
                                    json_schema_extra={'group': 'Device', 'order': 20})
    transport_protocol: TransportProtocol = Field(default=TransportProtocol.tcp,
                                                  validation_alias=AliasChoices('transport_protocol', 'transport'),
                                                  description='tcp, udp, tls or serial.',
                                                  json_schema_extra={'group': 'Connection', 'order': 10})
    # Master role: the device (or gateway) to reach, or the serial port. Slave role over serial: the serial port to
    # serve on. Required in both of those cases.
    device_address: str | None = Field(default=None,
                                       description='Master: the device or gateway to reach, or the serial port. Slave '
                                                   'over serial: the port to serve on.',
                                       json_schema_extra={'group': 'Connection', 'order': 20})
    # Slave role over tcp, udp or tls: the interface to listen on. Required there, with no default: the served
    # registers are master-writable, so listening on every interface (0.0.0.0) has to be asked for.
    bind_host: str | None = Field(default=None, validation_alias=AliasChoices('bind_host', 'listen_host'),
                                  description='Slave over tcp, udp or tls: the interface to listen on; 0.0.0.0 for '
                                              'every interface. Required there.',
                                  json_schema_extra={'group': 'Connection',
                                                     'show_when': {'driver_role': ['server', 'slave', 'outstation']},
                                                     'order': 50})
    # TLS. Master role: ca_path verifies the server (the system CAs when blank; tls_verify false skips the check),
    # cert_path/key_path is this master's certificate for servers that require client authentication. Slave role: the
    # server certificate and key, and the CA that signed the masters' certificates when client_auth is on.
    cert_path: str | None = Field(default=None, validation_alias=AliasChoices('cert_path', 'certfile', 'cert'),
                                  description="Master: this master's certificate for servers requiring client "
                                              'authentication. Slave: the server certificate.',
                                  json_schema_extra={'group': 'TLS', 'advanced': True,
                                                     'show_when': {'transport_protocol': 'tls'}, 'order': 110})
    key_path: str | None = Field(default=None, validation_alias=AliasChoices('key_path', 'keyfile', 'key'),
                                 description='The private key for cert_path.',
                                 json_schema_extra={'group': 'TLS', 'advanced': True,
                                                    'show_when': {'transport_protocol': 'tls'}, 'order': 120})
    ca_path: str | None = Field(default=None, validation_alias=AliasChoices('ca_path', 'cafile', 'ca'),
                                description='Master: the CA that verifies the server (system CAs when blank). Slave: '
                                            "the CA that signed the masters' certificates.",
                                json_schema_extra={'group': 'TLS', 'advanced': True,
                                                   'show_when': {'transport_protocol': 'tls'}, 'order': 130})
    tls_verify: bool = Field(default=True,
                             description='Master: verify the server certificate; false skips the check.',
                             json_schema_extra={'group': 'TLS', 'advanced': True,
                                                'show_when': {'transport_protocol': 'tls'}, 'order': 140})
    client_auth: bool = Field(default=False, description='Slave: require masters to present a certificate.',
                              json_schema_extra={'group': 'TLS', 'advanced': True,
                                                 'show_when': {'transport_protocol': 'tls'}, 'order': 150})
    # Serial: whether the adapter echoes what the master sends (half-duplex RS-485 adapters without echo suppression).
    handle_local_echo: bool = Field(default=False,
                                    description='Whether the adapter echoes what the master sends (half-duplex RS-485 '
                                                'without echo suppression).',
                                    json_schema_extra={'group': 'Serial', 'advanced': True,
                                                       'show_when': {'transport_protocol': 'serial'}, 'order': 200})
    # None resolves to 802 for TLS and 502 otherwise. Ignored for serial.
    port: int | None = Field(default=None,
                             description='Blank resolves to 802 for TLS and 502 otherwise; ignored for serial.',
                             json_schema_extra={'group': 'Connection', 'order': 30})
    unit_id: int = Field(default=1, validation_alias=AliasChoices('unit_id', 'device_id', 'slave_id'),
                         description='The Modbus unit (slave) identifier.',
                         json_schema_extra={'group': 'Connection', 'order': 40})
    addressing: Addressing = Field(default=Addressing.offset,
                                   description='How registry addresses are counted: offset (0-based), address '
                                               '(1-based) or offset_plus.',
                                   json_schema_extra={'group': 'Protocol and timing', 'order': 60})
    # Default byte order within each register; 'little' swaps the two bytes. A point may override it.
    byte_order: ByteOrder = Field(default=ByteOrder.big,
                                  description="Default order of the two bytes in each register; 'little' swaps them. "
                                              'A point may override it.',
                                  json_schema_extra={'group': 'Protocol and timing', 'order': 75})
    # Read the device identification objects (FC43: vendor, product code, revision, model ...) at registration.
    device_identification: bool = Field(default=False,
                                        description='Read the device identification (FC43: vendor, product, revision, '
                                                    'model) when the device registers and keep it as device metadata.',
                                        json_schema_extra={'group': 'Device', 'order': 30})
    # Default word order for multi-register values; a point may override it.
    word_order: WordOrder = Field(default=WordOrder.big, validation_alias=AliasChoices('word_order', 'endian'),
                                  description='Default word order for multi-register values; a point may override it.',
                                  json_schema_extra={'group': 'Protocol and timing', 'order': 70})
    # Which write functions to use; see WriteMode. modbus_tk's write_multiple_registers (true/false) is accepted.
    write_mode: WriteMode = Field(default=WriteMode.auto,
                                  description='auto: FC06/FC05 for one register or coil and FC16/FC15 for more, '
                                              'learning what the unit refuses; single: FC06/FC05 only; multiple: '
                                              'FC16/FC15 only.',
                                  json_schema_extra={'group': 'Protocol and timing', 'order': 95})
    # Largest run of unconfigured registers the proxy may read through to merge two requests into one.
    max_gap: int = Field(default=0, ge=0,
                         description='Largest run of unconfigured registers the proxy may read through to merge two '
                                     'requests into one.',
                         json_schema_extra={'group': 'Protocol and timing', 'order': 100})
    # Device timeout: how long the proxy waits for the device to answer one request before retrying.
    timeout: float = Field(default=3.0, gt=0,
                           description='How long the proxy waits for the device to answer one request before retrying.',
                           json_schema_extra={'group': 'Protocol and timing', 'unit': 's', 'order': 80})
    retries: int = Field(default=3, ge=0,
                         description='How many times the proxy retries a request the device did not answer before '
                                     'it fails.',
                         json_schema_extra={'group': 'Protocol and timing', 'order': 90})
    # How long to wait for the proxy's reply to a read or write. Must exceed the device timeout: behind a shared
    # gateway a request queues until the other units' requests (including their timeout-and-retry cycles) finish.
    # Defaults to three full timeout-and-retry cycles, and at least 30 seconds.
    reply_timeout: float | None = Field(default=None, gt=0,
                                        description="How long to wait for the proxy's reply to a read or write; "
                                                    'defaults to three timeout-and-retry cycles, at least 30 s.',
                                        json_schema_extra={'group': 'Proxy', 'advanced': True, 'unit': 's',
                                                           'order': 210})
    # How long to wait for the proxy process to start and register before declaring setup failed.
    registration_timeout: float = Field(default=30.0, gt=0,
                                        description='How long to wait for the proxy process to start and register '
                                                    'before declaring setup failed.',
                                        json_schema_extra={'group': 'Proxy', 'advanced': True, 'unit': 's',
                                                           'order': 220})
    persistent_connection: bool = Field(default=True, description='Keep one IPC connection to the proxy open for every'
                                        ' request and push instead of one connection per message.',
                                        json_schema_extra={'group': 'Proxy', 'advanced': True, 'order': 230})
    # Serial settings.
    baudrate: int = Field(default=9600, validation_alias=AliasChoices('baudrate', 'baud_rate'),
                          description='Serial line speed in bits per second.',
                          json_schema_extra={'group': 'Serial', 'advanced': True,
                                             'show_when': {'transport_protocol': 'serial'}, 'order': 160})
    bytesize: int = Field(default=8, ge=5, le=8,
                          description='Data bits per character (5 to 8).',
                          json_schema_extra={'group': 'Serial', 'advanced': True,
                                             'show_when': {'transport_protocol': 'serial'}, 'order': 170})
    parity: Parity = Field(default=Parity.none,
                           description='Serial parity: none, even, odd, mark or space.',
                           json_schema_extra={'group': 'Serial', 'advanced': True,
                                              'show_when': {'transport_protocol': 'serial'}, 'order': 180})
    stopbits: StopBits = Field(default=StopBits.one, validation_alias=AliasChoices('stopbits', 'stop_bits'),
                               description='Stop bits per character: 1, 1.5 or 2.',
                               json_schema_extra={'group': 'Serial', 'advanced': True,
                                                  'show_when': {'transport_protocol': 'serial'}, 'order': 190})
    # All Modbus devices share one proxy process unless a group is named here.
    proxy_group: str | None = Field(default=None,
                                    description='All Modbus devices share one proxy process unless a group is named '
                                                'here.',
                                    json_schema_extra={'group': 'Proxy', 'advanced': True, 'order': 240})
    # Optional modbus_tk-style register map (normally a config:// reference to a CSV, resolved to its rows by the
    # configuration store). Registry rows lacking an address or data type are completed from the map row with the
    # same Register Name; see merge_register_map. Never required when the registry is complete on its own.
    register_map: list[dict] | None = Field(default=None,
                                            description='Optional modbus_tk-style register map (a config:// CSV) that '
                                                        'completes registry rows lacking an address or data type.',
                                            json_schema_extra={'group': 'Proxy', 'advanced': True, 'order': 250})

    @model_validator(mode='before')
    @classmethod
    def _legacy_keys_and_serial_inference(cls, data):
        """Legacy device configurations: ACE's ``ip_address`` and ``retry_attempts`` map to device_address and
        retries; keys that mean nothing here are logged with what replaces them; a serial device path (or modbus_tk's
        ``port: 0``) without a transport_protocol means serial."""
        if not isinstance(data, dict):
            return data
        data = dict(data)
        device = data.get('device_address') or data.get('ip_address') or ''
        if 'ip_address' in data and 'device_address' not in data:
            data['device_address'] = data.pop('ip_address')
        if 'retry_attempts' in data and 'retries' not in data:
            data['retries'] = data.pop('retry_attempts')
            _log.info(f'{device}: retry_attempts is read as retries.')
        for key, hint in LEGACY_REMOTE_KEYS.items():
            if key in data:
                _log.warning(f'{device}: configuration key {key!r} is not used: {hint}.')
        if not any(k in data for k in ('transport_protocol', 'transport')):
            address = str(device)
            port = data.get('port')
            if _SERIAL_DEVICE.match(address) or port in (0, '0'):
                data['transport_protocol'] = 'serial'
                _log.info(f'{device}: no transport_protocol given; the device address names a serial port, so the'
                          ' transport is serial.')
        return data

    @model_validator(mode='before')
    @classmethod
    def _write_multiple_registers_alias(cls, data):
        """modbus_tk's ``write_multiple_registers`` (default true) names the two fixed write modes."""
        if isinstance(data, dict) and 'write_multiple_registers' in data and 'write_mode' not in data:
            data = dict(data)
            flag = data.pop('write_multiple_registers')
            if isinstance(flag, str):
                flag = flag.strip().lower() not in ('false', 'f', 'no', 'n', '0', '')
            data['write_mode'] = 'multiple' if flag else 'single'
        return data

    @field_validator('register_map', mode='before')
    @classmethod
    def _normalize_register_map(cls, v, info):
        return normalize_register_map(v, str((info.data or {}).get('device_address', '')))

    @field_validator('addressing', mode='before')
    @classmethod
    def _normalize_addressing(cls, v):
        v = _lower_or_none(v)
        return 'offset' if v in (None, 'exact') else v

    @field_validator('driver_role', mode='before')
    @classmethod
    def _role(cls, v):
        if isinstance(v, str):
            v = v.lower().strip() or 'master'
            return ROLE_ALIASES.get(v, v)
        return DriverRole.master if v is None else v

    @model_validator(mode='after')
    def _check_role_fields(self):
        if self.driver_role is DriverRole.master and not self.device_address:
            raise ValueError('A Modbus master needs the device_address of the device or gateway to reach.')
        if self.driver_role is DriverRole.slave:
            if self.transport_protocol is TransportProtocol.serial and not self.device_address:
                raise ValueError('A Modbus unit served over serial needs the device_address of the serial port.')
            if self.transport_protocol is TransportProtocol.tls and (not self.cert_path or not self.key_path):
                raise ValueError('A Modbus unit served over TLS needs cert_path and key_path (its server certificate).')
            if self.transport_protocol is not TransportProtocol.serial and not self.bind_host:
                raise ValueError(f'A Modbus unit served over {self.transport_protocol.value} needs the bind_host to '
                                 'listen on (0.0.0.0 for every interface).')
        return self

    @property
    def is_server(self) -> bool:
        return self.driver_role is DriverRole.slave

    @field_validator('parity', 'word_order', 'transport_protocol', 'write_mode', 'byte_order', mode='before')
    @classmethod
    def _lower(cls, v):
        v = _lower_or_none(v) if isinstance(v, str) else v
        return _BYTE_ORDER_SPELLINGS.get(v, _WORD_ORDER_SPELLINGS.get(v, v)) if isinstance(v, str) else v

    def unknown_keys(self) -> list[str]:
        """Configuration keys this driver does not define, for a warning at setup."""
        return sorted(k for k in (self.model_extra or {}) if k not in LEGACY_REMOTE_KEYS)

    @property
    def resolved_reply_timeout(self) -> float:
        if self.reply_timeout is not None:
            return self.reply_timeout
        return max(30.0, 3 * self.timeout * (self.retries + 1))

    @property
    def resolved_port(self) -> int:
        if self.port is not None:
            return self.port
        return 802 if self.transport_protocol is TransportProtocol.tls else 502

    def device_fields(self) -> dict:
        """What identifies the remote to the proxy: the device to reach, or the endpoint and unit to serve."""
        if self.is_server:
            fields = {'role': 'slave', 'transport_protocol': self.transport_protocol.value, 'unit_id': self.unit_id}
            if self.transport_protocol is TransportProtocol.serial:
                fields['device_address'] = self.device_address
            else:
                fields.update(bind_host=self.bind_host, port=self.resolved_port)
            return fields
        fields = {'role': 'master', 'device_address': self.device_address, 'device_type': self.transport_protocol.value}
        if self.transport_protocol is not TransportProtocol.serial:
            fields['port'] = self.resolved_port
        return fields

    def client_options(self) -> dict:
        """pymodbus client settings sent with the master role's registration."""
        options = {'timeout': self.timeout, 'retries': self.retries}
        if self.transport_protocol is TransportProtocol.serial:
            options.update(baudrate=self.baudrate, bytesize=self.bytesize, parity=self.parity.pymodbus,
                           stopbits=self.stopbits.value, handle_local_echo=self.handle_local_echo)
        elif self.transport_protocol is TransportProtocol.tls:
            options.update(ca_path=self.ca_path, cert_path=self.cert_path, key_path=self.key_path, tls_verify=self.tls_verify)
        return options

    def listener_options(self) -> dict:
        """Slave role: what the proxy needs to open the endpoint besides device_fields (TLS files, serial settings)."""
        if self.transport_protocol is TransportProtocol.tls:
            return {'cert_path': self.cert_path, 'key_path': self.key_path, 'ca_path': self.ca_path, 'client_auth': self.client_auth}
        if self.transport_protocol is TransportProtocol.serial:
            return {'baudrate': self.baudrate, 'bytesize': self.bytesize, 'parity': self.parity.pymodbus, 'stopbits': self.stopbits.value}
        return {}

    def proxy_key(self) -> tuple:
        """Selects the proxy process. Constant by default so all Modbus devices share one."""
        return ('modbus',) if self.proxy_group is None else ('modbus', self.proxy_group)
