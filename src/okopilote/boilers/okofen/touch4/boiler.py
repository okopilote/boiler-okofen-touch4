import logging
import sys
from math import isclose
from time import sleep

from okopilote.devices.common.abstract import AbstractBoiler

from .touch import Touch, OpMode, TouchErrorNoData

logger = logging.getLogger(__name__)


def from_conf(conf):
    kwargs = {}
    if "readonly" in conf:
        kwargs["readonly"] = conf.getboolean("readonly")
    if "room_t_set_min" in conf:
        kwargs["room_t_set_min"] = conf.getfloat("room_t_set_min")
    if "room_t_set_max" in conf:
        kwargs["room_t_set_max"] = conf.getfloat("room_t_set_max")
    if "boiler_flow_t_min" in conf:
        kwargs["boiler_flow_t_min"] = conf.getfloat("boiler_flow_t_min")
    if "boiler_flow_t_max" in conf:
        kwargs["boiler_flow_t_max"] = conf.getfloat("boiler_flow_t_max")
    if "fire_flow_coef" in conf:
        kwargs["fire_flow_coef"] = conf.getfloat("fire_flow_coef")

    return Boiler(url=conf.get("url"), password=conf.get("password"), **kwargs)


def _isclose(a, b):
    try:
        return isclose(a, b, abs_tol=sys.float_info.epsilon)
    except TypeError:
        return a is b or a == b


class Boiler(AbstractBoiler):

    def __init__(
        self,
        url,
        password,
        readonly=False,
        room_t_set_min=14.0,
        room_t_set_max=22.0,
        boiler_flow_t_min=70.0,
        boiler_flow_t_max=89.0,
        fire_flow_coef=0.041,
    ):
        self.touch = Touch(url, password, readonly=readonly)
        self.room_t_set_min = room_t_set_min
        self.room_t_set_max = room_t_set_max
        self.boiler_flow_t_min = boiler_flow_t_min
        self.boiler_flow_t_max = boiler_flow_t_max
        # Coefficient fire -> flow: how many calories from the fire will become
        # boiler flow calories? Example with those measures:
        #   t₀: T_flow₀=77.2°T, T_fire₀=646.8°C
        #   t₁: T_flow₁=89,2°C, T_fire₁=354,1°C
        #   coef = (T_flow₁ - T_flow₀)/(T_fire₀ - T_fire₁) = 0.041
        self.fire_flow_coef = fire_flow_coef
        # Backup Pelletronic op mode and temperature setpoint to be able
        # to restore those values after enforcing
        self._bk_op_mode = None
        self._force_op_mode = None
        self._bk_room_t_set = None
        self._force_room_t_set = None
        self._setpoint_min_delta = None
        self._effective_setpoint_delta = None
        self._futur_boiler_flow_t = None

    @property
    def accept_control(self):
        """Is the boiler set up to be controlled?"""
        if self.touch.hc_op_mode in [OpMode.AUTO, OpMode.HEATING]:
            return True
        else:
            sleep(1)
            self.acquire()
            if self.touch.hc_op_mode in [OpMode.AUTO, OpMode.HEATING]:
                return True
            else:
                return False

    @property
    def ambiant_temperature(self):
        """Ambiant temperature measured by the boiler’s sensor"""
        return self.touch.room_t

    @property
    def delivering_heat(self):
        """Is the heating circuit delivering heat?"""
        return self.touch.hc_pumping

    @property
    def generating_heat(self):
        """Is the boiler generating heat?"""
        return self.touch.boiler_fired

    @property
    def heat_high(self):
        """True if the water circuit temperature is high enough to avoid igniting fire"""
        if self.heat_very_high or self.touch.boiler_flow_t > max(
            self.boiler_flow_t_min, self.touch.boiler_flow_t_set
        ):
            return True
        else:
            return False

    @property
    def heat_very_high(self):
        """True if boiler heat, including fire, is too high"""
        self._futur_boiler_flow_t = round(
            self.touch.boiler_flow_t
            + (self.touch.boiler_fire_t - self.boiler_flow_t_max) * self.fire_flow_coef,
            1,
        )
        if (
            self.touch.boiler_flow_t > self.boiler_flow_t_min
            and self._futur_boiler_flow_t > self.boiler_flow_t_max
        ):
            return True
        else:
            return False

    def acquire(self):
        self.touch.load_data()

    def force_heating(self, delta=0.0):
        """
        Force heating room by setting the heating circuit operation mode to
        "heating" and by rising the temperature set high enough or by delta.
        """
        self._force_hc_op_mode()
        self._setpoint_min_delta = self._compute_min_setpoint_delta()
        self._effective_setpoint_delta = max(
            self.touch.room_t_set_round(delta), self._setpoint_min_delta
        )
        logger.debug(f"setpoint_delta={self._effective_setpoint_delta}")
        self._force_room_setpoint(self._effective_setpoint_delta)

    def release_heating(self):
        """
        Restore the Pelletronic operation mode and temperature set to their
        values before the enforcement.
        """

        self._release_hc_op_mode()
        self._release_room_setpoint()

    def dump(self):
        """Dump internal state as JSON"""
        dump = {k: v for k, v in vars(self).items() if not k.startswith("_")}
        for k in (
            "_bk_op_mode",
            "_force_op_mode",
            "_bk_room_t_set",
            "_force_room_t_set",
            "_setpoint_min_delta",
            "_effective_setpoint_delta",
            "_futur_boiler_flow_t",
        ):
            dump[k] = getattr(self, k)

        dump["livedata"] = {}
        for k in (
            "accept_control",
            "ambiant_temperature",
            "delivering_heat",
            "generating_heat",
            "heat_high",
            "heat_very_high",
        ):
            try:
                dump["livedata"][k] = getattr(self, k)
            except TouchErrorNoData:
                dump["livedata"][k] = None

        dump["touch"] = self.touch.dump()
        return dump

    def enable_dry_run_mode(self):
        """Enable dry run."""
        self.touch.readonly = True

    def _compute_min_setpoint_delta(self):
        """
        The minimum delta between measured room temperature and setpoint to force
        heating.
        """
        # As long as the heat circuit setpoint has not been risen, the boiler has not
        # started its heat cycle, so we need a big delta.
        if self.touch.hc_flow_t_set < 20:
            return 1.2
        # When the boiler is not fired but the flow is too hot, apply a minimum delta
        # to keep the pump running.
        elif not self.touch.boiler_fired and self.heat_very_high:
            return 0.3
        # Here we can take the risk to have the boiler stop its heat cycle
        elif self.touch.boiler_fired and self.heat_high:
            return 0.1
        # This default delta may be enough to keep the boiler heating
        else:
            return 0.3

    def _force_hc_op_mode(self):
        """Switch heating circuit operation mode to heating mode."""
        if self.touch.hc_op_mode is not OpMode.HEATING:
            logger.info(
                "Force Pelletronic op mode from "
                + f"{self.touch.hc_op_mode.name} to {OpMode.HEATING.name}"
            )
            # Backup op mode as it will be restored when releasing heating
            self._bk_op_mode = self.touch.hc_op_mode
            self._force_op_mode = OpMode.HEATING
            self.touch.hc_op_mode = OpMode.HEATING
            logger.debug(
                f"force_op_mode={self._force_op_mode}, bk_op_mode="
                + f"{self._bk_op_mode}"
            )

    def _force_room_setpoint(self, offset):
        """Rise room temperature setpoint to have it heated."""
        previous_force_t = self._force_room_t_set
        previous_room_t_set = self.touch.room_t_set
        self._force_room_t_set = self._round_t(
            min(self.touch.room_t + offset, self.room_t_set_max)
        )
        if not _isclose(self._force_room_t_set, self.touch.room_t_set):
            logger.info(
                "Change living temperature set from "
                + f"{self.touch.room_t_set}°C to {self._force_room_t_set}°C"
                + f"(T_living={self.touch.room_t}°C)"
            )
            if _isclose(self._force_room_t_set, self.room_t_set_max):
                logger.warning("Room t setpoint is risen to its maximum")
            self.touch.room_t_set = self._force_room_t_set
            logger.debug(f"force_room_t_set={self._force_room_t_set}")
        # Backup temperature setpoint…
        if self._force_room_t_set is not None:
            # …except when its value comes from a previous forcing.
            for i in [
                self._force_room_t_set,
                previous_force_t,
                self._bk_room_t_set,
            ]:
                if _isclose(previous_room_t_set, i):
                    break
            else:
                self._bk_room_t_set = previous_room_t_set
                logger.debug(f"bk_room_t_set={self._bk_room_t_set}")

    def _release_hc_op_mode(self):
        """Revert operation mode to its value before being forced."""
        if (
            self._bk_op_mode is not None
            and self.touch.hc_op_mode is self._force_op_mode
        ):
            logger.info(f"Restore op mode to {self._bk_op_mode.name}")
            self.touch.hc_op_mode = self._bk_op_mode
            # Erase backup values
            self._bk_op_mode, self._force_op_mode = None, None

    def _release_room_setpoint(self):
        """Restore temperature set to its value before being forced."""
        # The code for restoring the setpoint that was set before forcing heat is
        # buggy, so we just restore a fixed value.
        self.touch.room_t_set = self.room_t_set_min
        # if (self.bk_room_t_set is not None and round(self.touch.room_t_set, 1)
        #        == round(self.force_room_t_set, 1)):
        if self._bk_room_t_set is not None and _isclose(
            self.touch.room_t_set, self._force_room_t_set
        ):
            logger.info(f"Restore living t set to {self._bk_room_t_set}°C")
            self.touch.room_t_set = self._bk_room_t_set
            # Erase backup values
            self._bk_room_t_set, self._force_room_t_set = None, None

    def _round_t(self, value):
        """Round value at the same precision as Touch room temperature."""
        return self.touch.room_t_set_round(value)
