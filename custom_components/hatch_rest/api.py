"""pyhatchbabyrestasync.

Derived from kjoconnor's pyhatchbabyrest repo.
All rights reserved.
https://github.com/kjoconnor/pyhatchbabyrest/blob/master/LICENSE

"""

import asyncio
from datetime import datetime
import logging
from time import monotonic

from collections.abc import Callable

from bleak.backends.device import BLEDevice
from bleak_retry_connector import (
    BleakAbortedError,
    BleakClientWithServiceCache,
    BleakConnectionError,
    BleakNotFoundError,
    BleakOutOfConnectionSlotsError,
    establish_connection,
)

from .const import CHAR_FEEDBACK, CHAR_TX, PyHatchBabyRestSound

_LOGGER = logging.getLogger(__name__)


def _assert_value(check_val: list[str], index: int, assert_val: str):
    if check_val[index] != assert_val:
        raise ValueError(f'response[{index}] "{check_val[index]}" != "{assert_val}"')


class PyHatchBabyRestAsync:
    """An asynchronous interface to a Hatch Rest device using bleak."""

    def __init__(
        self,
        ble_device: BLEDevice,
        ble_device_callback: Callable[[], BLEDevice | None] | None = None,
    ) -> None:
        """Init PyHatchBabyRestAsync."""
        self.device = ble_device
        self.address = ble_device.address
        # Returns the freshest BLEDevice (and so the proxy that currently hears
        # the Hatch) instead of the one captured at startup.
        self._ble_device_callback = ble_device_callback
        # One operation at a time: a poll and a command must never overlap.
        self._op_lock = asyncio.Lock()

        self._client: BleakClientWithServiceCache | None = None
        self._active_operations: int = 0

        # connection synchronization primitizes / state
        self._connection_cv = asyncio.Condition()
        self._connecting: bool = False

        # cached device state
        self.color: tuple[int, int, int] | None = None
        self.brightness: int | None = None
        self.sound: PyHatchBabyRestSound | None = None
        self.volume: int | None = None
        self.power: bool | None = None

    def _set_active_operations(self, amount: int):
        """Change the number of running tasks."""
        if amount > 0:
            _LOGGER.debug("Incrementing self._active_operations by %d", amount)
            self._active_operations += 1
        if amount < 0:
            _LOGGER.debug("Decrementing self._active_operations by %d", abs(amount))
            self._active_operations -= 1
        _LOGGER.debug("self._active_operations = %d", self._active_operations)

    def _client_disconnected(self, client: BleakClientWithServiceCache) -> None:
        """Callback for when the client disconnects."""
        _LOGGER.debug("API client has successfully disconnected")
        self._client = None

    async def _client_connect(self) -> bool:
        """Connect to the device. Returns True when a client is connected."""
        async with self._connection_cv:
            if self._client and self._client.is_connected:
                _LOGGER.debug(
                    "self._client = %s and and self._client.is_connected = %s -- using existing connection",
                    self._client,
                    self._client.is_connected,
                )
                return True

            if self._connecting:
                _LOGGER.debug(
                    "self._connecting = %s -- wait for connection to establish",
                    self._connecting,
                )
                await self._connection_cv.wait()
                return self._client is not None

            _LOGGER.debug("No existing connection -- setting self._connecting = True")
            self._connecting = True

        try:
            client = await establish_connection(
                BleakClientWithServiceCache,
                self.device,
                self.device.address,
                disconnected_callback=self._client_disconnected,
                ble_device_callback=self._ble_device_callback,
                max_attempts=3,
            )
            _LOGGER.debug("Client connected: %s", client.is_connected)

        except (
            BleakNotFoundError,
            BleakOutOfConnectionSlotsError,
            BleakAbortedError,
            BleakConnectionError,
            Exception,  # noqa: BLE001
        ) as e:
            _LOGGER.warning("Exception during _client_connect -- %r", e)
            client = None

        async with self._connection_cv:
            self._connecting = False
            self._client = client
            self._connection_cv.notify_all()
        return client is not None

    async def _client_disconnect(self) -> None:
        """Disconnect from the device."""
        if self._client and self._active_operations == 0:
            # if self._client:
            _LOGGER.debug(
                "self._client = %s and self._running_tasks = %d, attempting to disconnect",
                # "self._client = %s, attempting to disconnect",
                self._client,
                self._active_operations,
            )
            try:
                await self._client.disconnect()

            except (
                BleakNotFoundError,
                BleakOutOfConnectionSlotsError,
                BleakAbortedError,
                BleakConnectionError,
                Exception,  # noqa: BLE001
            ) as e:
                _LOGGER.warning("Exception during _client_disconnect -- %r", e)
        else:
            _LOGGER.debug(
                "self._client = %s and self._running_tasks = %d, cannot currently disconnect",
                # "self._client = %s, cannot currently disconnect",
                self._client,
                self._active_operations,
            )

    async def _read_state(self) -> None:
        """Read and parse the device state over the current connection."""
        raw_char_read = await self._client.read_gatt_char(CHAR_FEEDBACK)  # pyright: ignore[reportOptionalMemberAccess]
        _LOGGER.debug("Raw char read from refresh_data: %s", raw_char_read)

        # A short / empty reply used to crash with IndexError; skip it instead.
        if len(raw_char_read) < 15:
            _LOGGER.debug("Ignoring short reply from Hatch Rest: %s", raw_char_read)
            return

        response = [hex(x) for x in raw_char_read]

        # Make sure the data is where we think it is
        _assert_value(response, 5, "0x43")  # color
        _assert_value(response, 10, "0x53")  # audio
        _assert_value(response, 13, "0x50")  # power

        red, green, blue, brightness = [int(x, 16) for x in response[6:10]]

        self.color = (red, green, blue)
        self.brightness = brightness
        self.sound = PyHatchBabyRestSound(int(response[11], 16))
        self.volume = int(response[12], 16)
        self.power = not bool(int("11000000", 2) & int(response[14], 16))
        _LOGGER.debug(
            "refresh_data: color=%s brightness=%s sound=%s volume=%s power=%s",
            self.color,
            self.brightness,
            self.sound,
            self.volume,
            self.power,
        )

    async def _send_command(self, command: str) -> bool:
        """Send a command to the device. Returns True if it was written.

        One connection is used for the write AND the follow-up state read, and
        a failed connect is not retried a second time afterwards.
        """
        async with self._op_lock:
            self._set_active_operations(1)
            try:
                for attempt in (1, 2):
                    if not await self._client_connect():
                        _LOGGER.warning(
                            "Could not connect to Hatch Rest %s to send %s",
                            self.address,
                            command,
                        )
                        return False
                    try:
                        await self._client.write_gatt_char(  # pyright: ignore[reportOptionalMemberAccess]
                            char_specifier=CHAR_TX,
                            data=bytearray(command, "utf-8"),
                            response=True,
                        )
                        break
                    except Exception as e:  # noqa: BLE001
                        _LOGGER.warning(
                            "Exception during _send_command (attempt %d) -- %r",
                            attempt,
                            e,
                        )
                        self._client = None  # force a fresh connection
                        if attempt == 2:
                            return False

                # seemingly need some time for Hatch Rest to "catch up"
                await asyncio.sleep(1)
                try:
                    await self._read_state()
                except Exception as e:  # noqa: BLE001
                    _LOGGER.debug("State read after command failed -- %r", e)
                return True
            finally:
                self._set_active_operations(-1)
                await self._client_disconnect()

    async def refresh_data(self):
        """Refresh data from Hatch Rest device."""
        # Skip the poll when no connectable proxy currently hears the Hatch.
        # Connecting would only burn ~20s per attempt while holding the lock,
        # which delays any command issued meanwhile. Checked before taking the
        # lock so a poll never queues up behind a command either.
        if (
            self._ble_device_callback is not None
            and self._ble_device_callback() is None
        ):
            _LOGGER.debug(
                "refresh_data: Hatch Rest %s not currently seen by any connectable "
                "proxy, skipping poll",
                self.address,
            )
            return

        async with self._op_lock:
            self._set_active_operations(1)
            try:
                if not await self._client_connect():
                    _LOGGER.debug("refresh_data: could not connect, keeping old state")
                    return
                await self._read_state()
            except Exception as e:  # noqa: BLE001
                _LOGGER.warning("Exception during refresh_data -- %r", e)
                self._client = None
            finally:
                self._set_active_operations(-1)
                await self._client_disconnect()

    async def turn_power_on(self):
        """Power on the Hatch Rest device."""
        command = f"SI{1:02x}"
        _LOGGER.debug("API command: turn_power_on")
        await self._send_command(command)

    async def turn_power_off(self):
        """Power off the Hatch Rest device."""
        command = f"SI{0:02x}"
        _LOGGER.debug("API command: turn_power_off")
        await self._send_command(command)

    async def set_sound(self, sound: int):
        """Set the sound of the Hatch Rest device."""
        command = f"SN{sound:02x}"
        _LOGGER.debug("API command: set_sound to %s", command)
        return await self._send_command(command)

    async def set_volume(self, volume: int):
        """Set the volume of the Hatch Rest device."""
        command = f"SV{volume:02x}"
        _LOGGER.debug("API command: set_volume to %s", command)
        return await self._send_command(command)

    async def set_color(self, red: int, green: int, blue: int):
        """Set the color of the Hatch Rest device."""
        command = f"SC{red:02x}{green:02x}{blue:02x}{self.brightness:02x}"
        _LOGGER.debug("API command: set_color to %s", command)
        return await self._send_command(command)

    async def set_brightness(self, brightness: int):
        """Set the brightness of the Hatch Rest device."""
        if self.color:
            command = f"SC{self.color[0]:02x}{self.color[1]:02x}{self.color[2]:02x}{brightness:02x}"
        _LOGGER.debug("API command: set_brightness to %s", command)
        return await self._send_command(command)

    @property
    def name(self):
        """Return the name of the Hatch Rest device."""
        return self.device.name
