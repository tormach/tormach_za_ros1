from types import SimpleNamespace
from unittest.mock import patch

import pytest

from hal_402_device_mgr.operator_messages import OperatorMessages


class FakeDrive(SimpleNamespace):
    def error_text(self):
        return f"code 0x{self.error_code:04X}: Test error"


class TestOperatorMessages:
    @pytest.fixture
    def rospy(self):
        with patch('hal_402_device_mgr.operator_messages.rospy') as mock:
            yield mock

    @pytest.fixture
    def obj(self, rospy):
        self.now = 0.0
        self.drives = [
            FakeDrive(
                operational=False,
                voltage_enabled=False,
                state='START',
                error_code=0,
            )
            for _ in range(6)
        ]
        return OperatorMessages(self.drives, clock=lambda: self.now)

    def set(self, joints=None, **attrs):
        for j in joints or range(1, 7):
            for k, v in attrs.items():
                setattr(self.drives[j - 1], k, v)

    def run(self, obj, seconds=1.5, step=0.1):
        # Run the manager's 10 Hz update loop
        for _ in range(int(round(seconds / step))):
            obj.update()
            self.now += step

    def messages(self, rospy):
        msgs = []
        for level in ('logerr', 'logwarn'):
            for call in getattr(rospy, level).call_args_list:
                msgs.append((level, call.args[0]))
        rospy.reset_mock()
        return msgs

    def start_up(self, obj, rospy, power_on=True):
        self.run(obj)
        self.set(
            operational=True,
            voltage_enabled=power_on,
            state='SWITCH ON DISABLED',
        )
        self.run(obj)
        assert self.messages(rospy) == []  # nothing at startup

    def test_estop_press_and_release(self, obj, rospy):
        self.start_up(obj, rospy)
        self.set(voltage_enabled=False)
        self.run(obj)
        assert self.messages(rospy) == [
            (
                'logerr',
                'E-stop pressed. Robot stopped. To continue, release the'
                ' E-stop and press Reset.',
            )
        ]
        self.set(voltage_enabled=True)
        self.run(obj)
        assert self.messages(rospy) == [
            ('logwarn', 'Robot power on. Press Reset to enable the robot.')
        ]

    def test_cabinet_off_with_estop_out(self, obj, rospy):
        # Motor power drops and one drive faults before the drives leave
        # the bus:  one power-loss message, no E-stop or fault messages
        self.start_up(obj, rospy)
        self.set(voltage_enabled=False)
        self.run(obj, 0.1)
        self.set([4], state='FAULT', error_code=0x0E08)
        self.run(obj, 0.3)
        self.set(operational=False)
        self.run(obj, 2.0)
        msgs = self.messages(rospy)
        assert msgs == [
            (
                'logerr',
                'Robot lost power. Check that the control cabinet is'
                ' switched on, then press Reset.',
            )
        ]
        assert obj.power_lost()

    def test_cabinet_on_estop_in(self, obj, rospy):
        self.start_up(obj, rospy, power_on=False)
        self.set(operational=False)
        self.run(obj)
        self.messages(rospy)
        self.set(operational=True, state='SWITCH ON DISABLED')
        self.run(obj)
        assert self.messages(rospy) == [
            (
                'logwarn',
                'Robot power restored. Release the E-stop, then press Reset.',
            )
        ]
        assert not obj.power_lost()
        self.set(voltage_enabled=True)
        self.run(obj)
        assert self.messages(rospy) == [
            ('logwarn', 'Robot power on. Press Reset to enable the robot.')
        ]

    def test_cabinet_on_estop_out(self, obj, rospy):
        self.start_up(obj, rospy)
        self.set(operational=False)
        self.run(obj)
        self.messages(rospy)
        self.set(operational=True, voltage_enabled=True)
        self.run(obj)
        assert self.messages(rospy) == [
            ('logwarn', 'Robot power on. Press Reset to enable the robot.')
        ]

    def test_one_joint_lost(self, obj, rospy):
        self.start_up(obj, rospy)
        self.set([3], operational=False)
        self.run(obj)
        msgs = self.messages(rospy)
        assert len(msgs) == 1
        assert msgs[0][0] == 'logerr'
        assert msgs[0][1].startswith('Robot lost contact with joint 3.')

    def test_joint_fault(self, obj, rospy):
        self.start_up(obj, rospy)
        self.set([2], state='FAULT', error_code=0x0E08)
        self.run(obj)
        assert self.messages(rospy) == [
            (
                'logerr',
                'Joint 2 has a fault (code 0x0E08: Test error). Press Reset.'
                ' If it happens again, note the code and contact Tormach'
                ' support.',
            )
        ]

    def test_short_glitch_not_reported(self, obj, rospy):
        self.start_up(obj, rospy)
        self.set(voltage_enabled=False)
        self.run(obj, 0.5)
        self.set(voltage_enabled=True)
        self.run(obj)
        assert self.messages(rospy) == []

    def test_fixed_messages(self, rospy):
        OperatorMessages.enabled()
        OperatorMessages.reset_blocked()
        rospy.loginfo.assert_called_once_with('Robot enabled.')
        rospy.logerr.assert_called_once_with(
            "Robot can't be enabled. Release the E-stop and make sure the"
            " control cabinet is on, then press Reset."
        )
