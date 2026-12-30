# VOLTTRON Modbus Driver Interface

![Python 3.10](https://img.shields.io/badge/python-3.10-blue.svg)
![Python 3.11](https://img.shields.io/badge/python-3.11-blue.svg)
[![Passing?](https://github.com/VOLTTRON/volttron-lib-modbus-driver/actions/workflows/run-tests.yml/badge.svg)](https://github.com/VOLTTRON/volttron-lib-modbus-driver/actions/workflows/run-tests.yml)
[![pypi version](https://img.shields.io/pypi/v/volttron-lib-modbus-driver.svg)](https://pypi.org/project/volttron-lib-modbus-driver/)

This interface lets the VOLTTRON Platform Driver poll and command Modbus devices over TCP, UDP, TLS, or serial.
All Modbus communication happens in the [Modbus Protocol Proxy](https://github.com/eclipse-volttron/lib-protocol-proxy-modbus),
a separate process shared by every Modbus device on the platform. The interface declares each device's registers and
their data types to the proxy once, then reads and writes decoded values by address. Grouping registers into requests,
padding, and value encoding are handled by the proxy.

## Pre-requisite

VOLTTRON (>=11.0.0rc0) should be installed and running.  Its virtual environment should be active.
Information on how to install of the VOLTTRON platform can be found
[here](https://github.com/eclipse-volttron/volttron-core/tree/v10)

## Automatically installed dependencies

* volttron-lib-base-driver >= 2.0.0rc5
* protocol-proxy-modbus >= 2.0.0rc3 (which brings pymodbus)

# Documentation
More detailed documentation can be found on [ReadTheDocs](https://eclipse-volttron.readthedocs.io/en/latest/external-docs/volttron-lib-modbus-driver/index.html#modbus-driver). The RST source
of the documentation for this component is located in the "docs" directory of this repository.


# Installation


1. If it is not already, install the VOLTTRON Platform Driver Agent:

    ```shell
    vctl install volttron-platform-driver --vip-identity platform.driver
    ```

1. Install the VOLTTRON Modbus Driver Library:

    ```shell
    poetry add --directory $VOLTTRON_HOME volttron-lib-modbus-driver
    ```

1. Store device and registry files for the Modbus device to the Platform Driver configuration store:

    * Create a config directory and navigate to it:

        ```shell
        mkdir config
        cd config
        ```

    * Create a file called `device_name.config`; it should contain a JSON object that specifies the configuration of your
      Modbus driver. An example of such a file is provided at the root of this project; the example file is named
      'modbus_example.config'. The following JSON is an example of a `modbus.config`:

         ```json
         {
             "driver_type": "modbus",
             "remote_config": {
                 "device_address": "10.0.0.4",
                 "port": 502,
                 "unit_id": 1
             },
             "registry_config": "config://modbus.csv",
             "interval": 15,
             "timezone": "US/Pacific"
         }
         ```

      The legacy key `driver_config` is accepted in place of `remote_config`.

    * Create another file called `device_name.csv`; it should contain all the points on the device that you want
      published to VOLTTRON. An example of such a CSV file is provided at the root of this project; the example CSV file
      is named 'modbus_example_registry.csv'. The following CSV file is an example:

        ```csv
        Volttron Point Name,Units,Writable,Point Address,Modbus Register,Table,Default Value,Notes
        ReturnAirCO2,PPM,FALSE,1001,>f,input,,CO2 reading
        CO2Stpt,PPM,TRUE,1003,>f,holding,1000,Setpoint
        UnitName,,TRUE,1005,string[6],holding,,Unit name
        reserved,,FALSE,1008,pad[2],holding,,Read through but never published
        Mode,,TRUE,1010,uint16,holding,,Operating mode
        FanStatus,,FALSE,3,bool,discrete_input,,Fan proof
        FanCmd,,TRUE,5,bool,coil,,Fan command
        ```

    * Add the Modbus driver config and CSV file to the Platform Driver configuration store:

         ```
         vctl config store platform.driver modbus.csv modbus.csv --csv
         vctl config store platform.driver devices/campus/building/modbus modbus.config
         ```

1. Observe Data

    To see data being published to the bus, install a [Listener Agent](https://github.com/eclipse-volttron/volttron-listener):

    ```
    vctl install volttron-listener --start
    ```

    Once installed, you should see the data being published by viewing the Volttron logs file that was created in step 2.
    To watch the logs, open a separate terminal and run the following command:

    ```
    tail -f <path to folder containing volttron.log>/volttron.log
    ```

# Configuration reference

## Device configuration (`remote_config`)

| Key | Default | Description |
|---|---|---|
| `device_address` | required | Host name or IP of the device or gateway, or the serial device path (`/dev/ttyUSB0`). |
| `transport_protocol` | `tcp` | `tcp`, `udp`, `tls`, or `serial`. |
| `port` | 502 (802 for TLS) | TCP/UDP/TLS port. Ignored for serial. |
| `unit_id` | 1 | Modbus unit (slave) id. `device_id` and `slave_id` are accepted aliases. Each unit gets its own device configuration; units behind one gateway share the proxy's connection to it. The default differs from Monolithic's `modbus` driver, whose `slave_id` defaulted to 0: a Monolithic configuration without a `slave_id` addressed unit 0 and now addresses unit 1. modbus_tk and pymodbus default to 1 as well. The specification reserves 0 for broadcast on serial lines and recommends 0xFF (255) for a Modbus TCP device addressed directly rather than through a gateway; most TCP devices answer any unit id, so set `unit_id` explicitly where the device is strict. |
| `addressing` | `offset` | How `Point Address` is expressed: `offset` (zero-based protocol address; `exact` is a synonym), `offset_plus` (one-based), or `address` (table-prefixed, e.g. 40001 for the first holding register). |
| `word_order` | `big` | Register order for multi-register values. `endian` is an accepted alias. A point may override this. |
| `byte_order` | `big` | Default order of the two bytes within each register; `little` swaps them. A point's `Byte Order` column overrides it. Note: ACE's modbus_enhanced used `Mixed Endian` for this; here, as in modbus_tk, `Mixed Endian` means word order. |
| `device_identification` | false | Read the FC43 device identification (vendor, product code, revision, model ...) when the device registers; it is logged, kept as device metadata and included in the device's health. |
| `write_mode` | `auto` | Which write functions are used. `auto`: FC06/FC05 for a single register or coil, FC16/FC15 for more; a unit that refuses one form with ILLEGAL FUNCTION is retried with the other and remembered. `multiple`: always FC16/FC15 (some meters reject FC06). `single`: always FC06/FC05; a writable value may then not span registers. modbus_tk's `write_multiple_registers: false` is accepted as `single`. |
| `max_gap` | 0 | Largest run of unconfigured registers the proxy may read through to merge two requests into one. |
| `timeout` | 3 | Seconds the proxy waits for the device to answer one request before retrying. |
| `retries` | 3 | Retries after the first attempt of each request. |
| `reply_timeout` | derived | Seconds the driver waits for the proxy's reply. Defaults to three full timeout-and-retry cycles and at least 30 seconds, so it outlasts requests queued behind other units on a shared gateway. |
| `registration_timeout` | 30 | Seconds to wait for the proxy process to start. |
| `baudrate`, `bytesize`, `parity`, `stopbits` | 9600, 8, `none`, 1 | Serial settings. `parity` is `none`, `even`, `odd`, `mark`, or `space`. |
| `proxy_group` | none | All Modbus devices share one proxy process. Name a group here to give a set of devices their own process. |
| `register_map` | none | Optional modbus_tk-style register map, normally `config://<name>.csv`. Registry rows that lack an address or data type are completed from the map row with the same `Register Name`; see [modbus_tk configurations](#modbus_tk-configurations). Never needed when the registry is complete on its own. |

## Registry columns

| Column | Description |
|---|---|
| `Volttron Point Name` | Topic segment for the point. Required unless `Register Name` is given, which is then used as the point name. |
| `Register Name` | Name shared with a `register_map` row (see below). Also the point name when `Volttron Point Name` is absent. |
| `Point Address` | Register (or coil) address, interpreted according to `addressing`. `Address` is accepted. Decimal, or hexadecimal with a `0x` prefix. |
| `Modbus Register` | Data type. Also accepted under `Data Type`, `Data Format`, or `Type`. Spellings: pymodbus names (`UINT16`, `INT32`, `FLOAT32`, `FLOAT64`, `STRING`, `BITS`), modbus_tk names (`uint16`, `int32`, `float`, `double`, `string[8]`, `bool`), or struct formats (`>f`, `>H`, `4H`, `8s`). |
| `Table` | `coil`, `discrete_input`, `holding`, or `input` (modbus_tk names such as `analog_output_holding_registers` are accepted), or `exception_status` for the FC07 status byte as one integer point (its address is ignored; use `value_of` and `bit` transforms for single flags), or `fifo_queue` (`fifo`) for the contents of the FIFO whose pointer register is at `Address`, read by FC24 as a list of up to 31 values (16-bit unsigned, or signed with Data Type `INT16`; read-only, one request per queue). Optional: booleans default to `coil` when writable and `discrete_input` otherwise; everything else defaults to `holding` when writable and `input` otherwise. |
| `Writable` | `TRUE` or `FALSE`. Points in read-only tables cannot be writable. |
| `Count` | Number of registers (or coils), when the type does not imply it, e.g. a string without a length. |
| `Word Order` / `Mixed Endian` | Per-point word order. `Mixed Endian: TRUE` is the legacy spelling of `little`. |
| `Byte Order` | Per-point byte order within each register (`big`, `little`); overrides the device's `byte_order`. |
| `Bit` | One bit (0 to 15) of the holding or input register at `Point Address`, as a boolean point of its own; the data type may be left blank. Several `Bit` rows and a whole-word row may share one register. A writable bit is written with FC22 mask write, or by read-modify-write on a device without FC22, so the other bits are kept. |
| `Default Value` | Raw register value written when the point is reverted. Otherwise the last polled value is used. |
| `Transform` | Conversion between the raw register value and the published value, applied by the platform driver framework for every interface: one function such as `scale(0.1)`, `mod10k(True)`, `scale_reg(scaling_point)` or `sunssf(W_SF)`, or several as `transform(scale(0.1), add(-40))`. Reads apply it, writes apply its inverse. See the base driver's documentation of point transforms. |
| `Units`, `Notes` | Metadata published with the point. |

### modbus_tk configurations

The modbus_tk driver split a device between a registry (`Volttron Point Name`, `Register Name`) and a register map
named by `register_map` in the device configuration (`Register Name`, `Address`, `Type`, `Units`, `Writable`, and
optionally `Default Value`, `Table`, `Mixed Endian`, `Description`). Such configurations work unchanged. Rows that
already carry an address and a data type are used as they are, so the map is only consulted for rows that need it.
Where a registry row and its map row both supply a field, the registry row wins; blank registry cells do not override
the map. A row that lacks an address or type and has no matching `Register Name` in the map is dropped with a warning
and the rest of the device is configured. A map file may also be used directly as the registry: each row is then
published under its `Register Name`.

### Legacy configurations

* A device address that is a serial port (`/dev/...`, `COM3`) or modbus_tk's `port: 0` with no `transport_protocol`
  is taken as serial.
* Two rows naming the same register: when they declare it alike and the first has no transform, the later row is read
  as a derived point, `value_of` the first, and a warning says so; otherwise it is dropped with a warning. Write the
  derived point explicitly (`Data Source` virtual) if that is what is meant.
* Legacy device keys are handled or explained in the log: `write_multiple_registers` and `retry_attempts` are read
  as `write_mode` and `retries`, `ip_address` as `device_address`; `xonxoff`, `name`, `device_type` and `retry_backoff`
  are ignored with a note saying why. Any other unknown key is listed in a warning.
* A `bool` data type in a holding or input register is one boolean (non-zero is true), as in modbus_tk; `bits` is
  the 16-bit list. `array(int16, 4)` is accepted for `int16[4]`.

### Device-level operations

Through the platform driver's `call` RPC (`vctl driver call`), on any topic of the device: `read_device_information`
(FC43, `read_code` 1 basic, 2 regular, 3 extended, 4 one `object_id`), `read_exception_status` (FC07),
`modbus_diagnostics` (FC08 sub-functions, FC17, FC11/12: `function` such as `query_data`, `bus_message_count`,
`report_device_id`, `comm_event_counter`), `file_record` (FC20/FC21, `action` and `records`) and `modbus_status`
(the proxy's counters for the connection and unit).

### Pad registers

A row whose data type is `pad` (or `pad[n]`) declares registers to read but never publish. Use pads to bridge gaps
between points so that they are fetched in one request. Pad rows must name their `Table`. They are not points: the
platform will not poll or publish them, and they do not appear in the device's topics.

## Slave role

With `"driver_role": "slave"` (or `server`) the device *is* a Modbus unit: the proxy serves it on the endpoint named
by `transport_protocol` and answers as `unit_id`, and the registry rows are the registers it serves. `tcp` (the
default), `udp` and `tls` listen on `bind_host:port` (`bind_host` is required: give the interface the masters reach,
or `0.0.0.0` for every interface; the port is 502, or 802 for `tls`; `tls` takes the server certificate
`cert_path`/`key_path` and, with `client_auth`, the `ca_path` the masters' certificates are checked against); `serial`
serves on the port `device_address` with the usual `baudrate`, `bytesize`, `parity` and `stopbits`. Several devices
configured with the same endpoint and different `unit_id`s are served by one listener, as one gateway or one serial
line would.

```json
{
    "remote_config": {
        "driver_type": "modbus",
        "driver_role": "slave",
        "bind_host": "0.0.0.0",
        "port": 502,
        "unit_id": 1
    },
    "registry_config": "config://served.csv"
}
```

```csv
Volttron Point Name,Address,Data Type,Units,Writable,Remote Writable,Table,Starting Value
ReturnAirCO2,1001,>f,PPM,TRUE,,,412.5
CO2Stpt,1003,>f,PPM,TRUE,TRUE,,1000
Name,1005,string[6],,TRUE,FALSE,holding,Rtu-1
FanStatus,3,bool,,TRUE,,,TRUE
FanCmd,5,bool,,TRUE,TRUE,,FALSE
```

* Rows default to `Data Source` `server` and `Writable` TRUE (`prepare_registry_config`): served points are never polled
  and the platform may set any of them, inputs included (they are the telemetry the unit serves). `set_point` stores the
  value in the register and the interface reflects it into the equipment tree and publishes it at once; `revert`
  restores `Starting Value`.
* `Remote Writable` says which points the master may write. Blank means no: a point goes to the input or discrete-input
  table unless it is remote-writable, in which case it goes to the holding or coil table (an explicit `Table` wins).
  Writes from the master to other points, to pads or to unregistered registers are refused with ILLEGAL DATA ADDRESS.
* The master's accepted writes are decoded and pushed to this interface, which publishes them like a change of value
  and records them as the points' last values.
* Restarts: on every (re)registration the interface sends the equipment tree's current values with the register table;
  a relaunched proxy takes them ahead of the starting values and pushes its whole table back. The proxy manager
  relaunches a proxy that dies, so a proxy crash costs nothing but the pause. Across a platform driver restart the served
  values come from the agent's configuration store (`state/<device topic>`, see the platform driver's documentation).

`tests/e2e_server_harness.py` runs this role end to end: a served unit and a master-role interface through one real proxy
process, including a proxy crash.

## Requests per poll

When the device registers with the proxy, the driver logs, per table, how many points and pads were configured and
how many requests each poll will take. Adjust pads and `max_gap` to reduce that number.

# Testing

```shell
pytest tests
```

The unit tests run against a fake proxy manager. `tests/test_end_to_end.py` additionally launches a real Modbus
proxy process and a pymodbus TCP simulator on a free local port; it needs no hardware.

`tests/test_driver_local.py` goes one level further: it starts a real VOLTTRON platform in a temporary home, installs
the Platform Driver, configures this driver against a local modbus_tk server, and reads and writes every struct data
type in both byte orders through `vctl driver`. It takes a few minutes, mostly platform start-up. Set
`MODBUS_SKIP_PLATFORM_TESTS=1` to skip it. `tests/test_driver_demo_board.py` runs the same flow against real hardware
when `MODBUS_TEST_IP` is set.

# Development

Please see the following for contributing guidelines [contributing](https://github.com/eclipse-volttron/volttron-core/blob/develop/CONTRIBUTING.md).

Please see the following helpful guide about [developing modular VOLTTRON agents](https://eclipse-volttron.readthedocs.io/en/latest/developing-volttron/developing-agents/agent-development.html)

# Disclaimer Notice

This material was prepared as an account of work sponsored by an agency of the
United States Government.  Neither the United States Government nor the United
States Department of Energy, nor Battelle, nor any of their employees, nor any
jurisdiction or organization that has cooperated in the development of these
materials, makes any warranty, express or implied, or assumes any legal
liability or responsibility for the accuracy, completeness, or usefulness or any
information, apparatus, product, software, or process disclosed, or represents
that its use would not infringe privately owned rights.

Reference herein to any specific commercial product, process, or service by
trade name, trademark, manufacturer, or otherwise does not necessarily
constitute or imply its endorsement, recommendation, or favoring by the United
States Government or any agency thereof, or Battelle Memorial Institute. The
views and opinions of authors expressed herein do not necessarily state or
reflect those of the United States Government or any agency thereof.
