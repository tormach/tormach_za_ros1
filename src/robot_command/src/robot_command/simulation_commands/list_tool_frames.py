from ..rpl import Command


class ListToolFrames(Command):
    name = 'list_tool_frames'

    def __init__(self):
        super().__init__()

    def execute(self):
        print(f'executing {self.name}')
        return []

    def __str__(self):
        return self.name
