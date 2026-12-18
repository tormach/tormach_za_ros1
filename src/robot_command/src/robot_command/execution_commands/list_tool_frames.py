from .frame_commands import ListFrameCommand
from ..interfaces import ToolFrameInterfaceSingleton


class ListToolFrames(ListFrameCommand):
    name = 'list_tool_frames'
    FRAME_INTERFACE = ToolFrameInterfaceSingleton

    def __init__(self):
        """
        Returns a list of the names of all defined tool frames.

        :return: List of tool frame name strings.

        **Examples**

        .. code-block:: python

            frames = list_tool_frames()
        """
        super().__init__()
