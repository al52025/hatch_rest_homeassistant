"""pyhatchbabyrestasync.

Derived from kjoconnor's pyhatchbabyrest repo.
All rights reserved.
https://github.com/kjoconnor/pyhatchbabyrest/blob/master/LICENSE

"""

import asyncio
import logging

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

DEFAULT_COLOR = (255, 255, 255)
DEFAULT_BRIGHTNESS = 255
DEFAULT_SOUND = PyHatchBabyRestSound.noise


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

        # last non-off values, so "turn on" can bring back what the user had
        self.last_brightness: int | None = None
        self.last_sound: PyHatchBabyRestSound | None = None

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
            _LOGGER.debug(
                "self._client = %s and self._running_tasks = %d, attempting to disconnect",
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
                self._client,
                self._active_operations,
            )

    async def _read_state(self) -> bool:
        """Read and parse the device state. Returns False on a short/empty reply."""
        raw_char_read = await self._client.read_gatt_char(CHAR_FEEDBACK)  # pyright: ignore[reportOptionalMemberAccess]
        _LOGGER.debug("Raw char read from refresh_data: %s", raw_char_read)

        # A short / empty reply used to crash with IndexError; skip it instead.
        if len(raw_char_read) < 15:
            _LOGGER.debug("Ignoring short reply from Hatch Rest: %s", raw_char_read)
            return False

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

        if self.brightness:
            self.last_brightness = self.brightness
        if self.sound != PyHatchBabyRestSound.none:
            self.last_sound = self.sound

        _LOGGER.debug(
            "refresh_data: color=%s brightness=%s sound=%s volume=%s power=%s",
            self.color,
            self.brightness,
            self.sound,
            self.volume,
            self.power,
        )
        return True

    def _matches(self, expected: dict[str, object] | None) -> bool:
        """Return True when the cached state equals every expected value."""
        if not expected:
            return True
        return all(getattr(self, key) == value for key, value in expected.items())

    async def _confirm_state(self, expected: dict[str, object] | None) -> None:
        """Read the state back after a command.

        The Hatch can take longer than a second to apply a command, so a stale
        first read is retried once. If the device still disagrees we keep what
        the device says (and log it); if it could not be read at all we fall
        back to the values we just commanded.
        """
        read_ok = False
        for delay in (1.0, 1.5):
            # seemingly need some time for Hatch Rest to "catch up"
            await asyncio.sleep(delay)
            try:
                read_ok = await self._read_state()
            except Exception as e:  # noqa: BLE001
                _LOGGER.debug("State read after command failed -- %r", e)
                read_ok = False
            if read_ok and self._matches(expected):
                return

        if not expected:
            return
        if read_ok:
            _LOGGER.warning(
                "Hatch Rest %s did not apply the command: expected %s but device reports "
                "power=%s brightness=%s sound=%s",
                self.address,
                expected,
                self.power,
                self.brightness,
                self.sound,
            )
        else:
            _LOGGER.debug("No usable read-back; assuming commanded state %s", expected)
            for key, value in expected.items():
                setattr(self, key, value)

    async def _send_commands(
        self, commands: list[str], expected: dict[str, object] | None = None
    ) -> bool:
        """Send one or more commands over a single connection.

        Returns True if they were written. `expected` is the state the device
        should report afterwards (power / brightness / sound).
        """
        async with self._op_lock:
            self._set_active_operations(1)
            try:
                for attempt in (1, 2):
                    if not await self._client_connect():
                        _LOGGER.warning(
                            "Could not connect to Hatch Rest %s to send %s",
                            self.address,
                            commands,
                        )
                        return False
                    try:
                        for index, command in enumerate(commands):
                            if index:
                                # give the Hatch a moment between back-to-back writes
                                await asyncio.sleep(0.5)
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

                await self._confirm_state(expected)
                return True
            finally:
                self._set_active_operations(-1)
                await self._client_disconnect()

    async def _send_command(
        self, command: str, expected: dict[str, object] | None = None
    ) -> bool:
        """Send a single command to the device."""
        return await self._send_commands([command], expected)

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

    # ------------------------------------------------------------------
    # High-level helpers. The Hatch has ONE power state; the light is "on"
    # when brightness > 0 and the sound is "on" when the sound is not "none".
    # Powering the device on makes it restore BOTH, so to get light-only or
    # sound-only we have to send the other half explicitly, in the same
    # connection.
    # ------------------------------------------------------------------

    @staticmethod
    def _color_command(rgb: tuple[int, int, int], brightness: int) -> str:
        return f"SC{rgb[0]:02x}{rgb[1]:02x}{rgb[2]:02x}{brightness:02x}"

    async def turn_on(
        self,
        *,
        light: bool | None = None,
        sound: bool | None = None,
        rgb: tuple[int, int, int] | None = None,
        brightness: int | None = None,
        source: int | None = None,
    ) -> bool:
        """Turn the light and/or sound on or off in one go.

        light / sound: True = make sure it is on, False = make sure it is off,
        None = leave it as it is (but see powering_on below).
        """
        commands: list[str] = []
        expected: dict[str, object] = {}
        off = PyHatchBabyRestSound.none
        powering_on = not self.power
        sound_playing = self.sound not in (None, off)

        if powering_on:
            commands.append(f"SI{1:02x}")
            expected["power"] = True

        if light is True:
            level = (
                brightness
                if brightness is not None
                else (self.brightness or self.last_brightness or DEFAULT_BRIGHTNESS)
            )
            color = rgb or self.color or DEFAULT_COLOR
            commands.append(self._color_command(color, level))
            expected["brightness"] = level
        elif light is False and (powering_on or self.brightness):
            color = self.color or DEFAULT_COLOR
            commands.append(self._color_command(color, 0))
            expected["brightness"] = 0

        if sound is True:
            current = self.sound if sound_playing else None
            target = source or current or self.last_sound or DEFAULT_SOUND
            if powering_on or source or current is None or target != current:
                commands.append(f"SN{int(target):02x}")
            expected["sound"] = PyHatchBabyRestSound(target)
        elif sound is False and (powering_on or sound_playing):
            commands.append(f"SN{int(off):02x}")
            expected["sound"] = off

        if not commands:
            return True
        return await self._send_commands(commands, expected)

    async def light_off(self) -> bool:
        """Turn the light off without touching the sound.

        If no sound is playing either, power the whole device off instead of
        leaving it "on" doing nothing.
        """
        if self.power and self.sound == PyHatchBabyRestSound.none:
            return await self._send_commands([f"SI{0:02x}"], {"power": False})
        color = self.color or DEFAULT_COLOR
        return await self._send_commands(
            [self._color_command(color, 0)], {"brightness": 0}
        )

    # ------------------------------------------------------------------
    # Low-level helpers (kept for compatibility)
    # ------------------------------------------------------------------

    async def turn_power_on(self):
        """Power on the Hatch Rest device."""
        _LOGGER.debug("API command: turn_power_on")
        await self._send_command(f"SI{1:02x}", {"power": True})

    async def turn_power_off(self):
        """Power off the Hatch Rest device."""
        _LOGGER.debug("API command: turn_power_off")
        await self._send_command(f"SI{0:02x}", {"power": False})

    async def set_sound(self, sound: int):
        """Set the sound of the Hatch Rest device."""
        command = f"SN{sound:02x}"
        _LOGGER.debug("API command: set_sound to %s", command)
        return await self._send_command(
            command, {"sound": PyHatchBabyRestSound(sound)}
        )

    async def set_volume(self, volume: int):
        """Set the volume of the Hatch Rest device."""
        command = f"SV{volume:02x}"
        _LOGGER.debug("API command: set_volume to %s", command)
        return await self._send_command(command)

    async def set_color(self, red: int, green: int, blue: int):
        """Set the color of the Hatch Rest device."""
        level = self.brightness or self.last_brightness or DEFAULT_BRIGHTNESS
        command = self._color_command((red, green, blue), level)
        _LOGGER.debug("API command: set_color to %s", command)
        return await self._send_command(command)

    async def set_brightness(self, brightness: int):
        """Set the brightness of the Hatch Rest device."""
        command = self._color_command(self.color or DEFAULT_COLOR, brightness)
        _LOGGER.debug("API command: set_brightness to %s", command)
        return await self._send_command(command, {"brightness": brightness})

    @property
    def name(self):
        """Return the name of the Hatch Rest device."""
        return self.device.name
