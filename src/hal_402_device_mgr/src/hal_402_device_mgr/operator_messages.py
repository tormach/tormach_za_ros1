"""Messages for the robot operator about robot power, E-stop and joint faults

The drive manager sees each drive's EtherCAT state, CiA 402 state and
"voltage enabled" status word bit.  This class turns changes in those
into a few plain messages on the status screen, instead of one or two
lines per drive.  The per-drive details stay in the log at INFO level.

On the ZA6 IS620N drives:
- E-stop:  drives stay on the bus and keep their logic power; motor
  power goes away (status word bit 4 clears), no error code.
- Control cabinet off:  all drives leave the bus within about 50 ms;
  one or two may report FAULT up to about 0.3 s before that.

A change is reported only once the drives have kept the new state for
`decide_delay` seconds, so a power loss that starts with a motor power
drop or a drive fault is reported once, as a power loss.
"""

import time

import rospy


class OperatorMessages:
    decide_delay = 1.0  # seconds

    def __init__(self, drives, clock=time.monotonic):
        # `drives` are Drive402 objects in joint order
        self.drives = drives
        self.clock = clock
        self.stable = None  # last reported snapshot
        self.pending_since = None

    @property
    def all_joints(self):
        return frozenset(range(1, len(self.drives) + 1))

    def snapshot(self):
        # Joints are numbered from 1 in drive order
        joints = list(enumerate(self.drives, start=1))
        offline = frozenset(j for j, d in joints if not d.operational)
        online = [(j, d) for j, d in joints if d.operational]
        power_on = bool(online) and all(d.voltage_enabled for _, d in online)
        faults = frozenset(j for j, d in online if d.state == 'FAULT')
        return offline, power_on, faults

    def update(self):
        snap = self.snapshot()
        if self.stable is None:
            # Startup:  nothing to report until all drives are on the bus
            # the first time
            if not snap[0]:
                self.stable = snap
            return
        if snap == self.stable:
            self.pending_since = None
            return
        now = self.clock()
        if self.pending_since is None:
            self.pending_since = now
            return
        if now - self.pending_since < self.decide_delay:
            return
        self.report(self.stable, snap)
        self.stable = snap
        self.pending_since = None

    def report(self, old, new):
        old_offline, old_power_on, old_faults = old
        new_offline, new_power_on, new_faults = new

        if new_offline == self.all_joints:
            if old_offline != self.all_joints:
                rospy.logerr(
                    "Robot lost power. Check that the control cabinet is"
                    " switched on, then press Reset."
                )
            return

        for j in sorted(new_offline - old_offline):
            rospy.logerr(
                f"Robot lost contact with joint {j}. Turn off the control"
                f" cabinet, check the cables to joint {j}, then turn the"
                " cabinet back on and press Reset."
            )
        if new_offline:
            return

        if old_offline:
            # All drives back on the bus
            if new_power_on:
                self.power_on_message()
            else:
                rospy.logwarn(
                    "Robot power restored. Release the E-stop, then press"
                    " Reset."
                )
        elif old_power_on and not new_power_on:
            rospy.logerr(
                "E-stop pressed. Robot stopped. To continue, release the"
                " E-stop and press Reset."
            )
        elif new_power_on and not old_power_on:
            self.power_on_message()

        for j in sorted(new_faults - old_faults):
            drive = self.drives[j - 1]
            rospy.logerr(
                f"Joint {j} has a fault ({drive.error_text()}). Press Reset."
                " If it happens again, note the code and contact Tormach"
                " support."
            )

    @staticmethod
    def power_on_message():
        rospy.logwarn("Robot power on. Press Reset to enable the robot.")

    @staticmethod
    def enabled():
        # Info, not a warning: the operator has nothing to do
        rospy.loginfo("Robot enabled.")

    @staticmethod
    def reset_blocked():
        rospy.logerr(
            "Robot can't be enabled. Release the E-stop and make sure the"
            " control cabinet is on, then press Reset."
        )

    def power_lost(self):
        # True while the last reported state has all drives off the bus
        return self.stable is not None and self.stable[0] == self.all_joints
