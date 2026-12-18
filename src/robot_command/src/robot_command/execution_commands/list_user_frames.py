from .frame_commands import ListFrameCommand
from ..interfaces import UserFrameInterfaceSingleton


class ListUserFrames(ListFrameCommand):
    name = 'list_user_frames'
    FRAME_INTERFACE = UserFrameInterfaceSingleton

    def __init__(self):
        """
        Returns a list of the names of all defined user frames.

        :return: List of user frame name strings.

        **Examples**

        .. code-block:: python

            frames = list_user_frames()
        """
        super().__init__()
